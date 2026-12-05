/* Application states for startup, naming, gameplay, cutscenes and save menus. */
#include "content_ids.h"
#include "engine/world.h"
#include "engine/achievements.h"
#include "ui/achievements.h"
#include "platform/vircon32/platform.h"

#if defined(__clang__)
#define MAIN_NOINLINE __attribute__((noinline))
#else
#define MAIN_NOINLINE
#endif

static MAIN_NOINLINE void consume_action_edges(struct world_actions *actions)
{
    *(volatile int *)&actions->interact_pressed = 0;
    *(volatile int *)&actions->choice_move = 0;
    *(volatile int *)&actions->cancel_pressed = 0;
    *(volatile int *)&actions->menu_pressed = 0;
}

enum application_mode {
    APPLICATION_TITLE = 0,
    APPLICATION_PLAYING = 1,
    APPLICATION_PAUSED = 2,
    APPLICATION_LOAD_FROM_TITLE = 3,
    APPLICATION_LOAD_FROM_PAUSE = 4,
    APPLICATION_SAVE_FROM_PAUSE = 5,
    APPLICATION_CUTSCENE = 6,
    APPLICATION_LANGUAGE = 7,
    APPLICATION_NAME_ENTRY = 8,
    APPLICATION_ACHIEVEMENTS = 9
};

static int moved_choice(int current, int movement, int count)
{
    if (movement == 0)
        return current;
    platform_play_ui_sound(WORLD_UI_SOUND_MOVE);
    current += movement;
    if (current < 0)
        current = count - 1;
    if (current >= count)
        current = 0;
    return current;
}

/* Start a compiled cutscene while keeping the current world paused in memory. */
static void begin_world_cutscene(struct world_state *world)
{
    platform_update_audio(world);
    platform_begin_cutscene(world->dialogue, world->dialogue_node);
}

int main(void)
{
    struct world_state world;
    struct world_actions actions;
    int slot_states[PLATFORM_SAVE_SLOT_COUNT];
    int mode = APPLICATION_TITLE;
    int menu_choice = 0;
    int language_choice = 0;
    int slot_choice = 0;
    int storage_result;
    int simulation_frame;
    int cutscene_from_world = 0;
    int cutscene_to_title = 0;
    int achievement_choice = 0;
    int achievement_return_mode = APPLICATION_TITLE;
    unsigned int stored_achievements;
    int achievement_store_retry = 0;

    achievements_initialize();
    world_initialize(&world);
    world_set_player_name(&world, world.player_name);
    platform_initialize();
    world_set_language(platform_load_language());
    achievements_merge(platform_load_achievements());
    stored_achievements = achievements_unlocked();
    platform_play_music_track(generated_runtime_title_music);
    if (generated_runtime_title_cutscene >= 0) {
        int dialogue = generated_runtime_title_cutscene;
        int start_node = generated_runtime_dialogues[dialogue].starts[0].node;
        platform_begin_cutscene(dialogue, start_node);
        cutscene_to_title = 1;
        mode = APPLICATION_CUTSCENE;
    }
    world_seed_random(&world, platform_random_seed());
    storage_result = platform_query_save_slots(slot_states);
    simulation_frame = platform_frame_counter();

    for (;;) {
        platform_poll_actions(&actions);

        if (mode == APPLICATION_PLAYING) {
            if (world_dialogue_is_cutscene(&world)) {
                begin_world_cutscene(&world);
                cutscene_from_world = 1;
                mode = APPLICATION_CUTSCENE;
            } else if (actions.menu_pressed) {
                mode = APPLICATION_PAUSED;
                menu_choice = 0;
                storage_result = PLATFORM_STORAGE_OK;
                platform_begin_menu();
            } else {
                int current_frame = platform_frame_counter();
                int update_count = current_frame - simulation_frame;
                int update;
                if (update_count < 1)
                    update_count = 1;
                if (update_count > 4) {
                    update_count = 4;
                    simulation_frame = current_frame;
                } else {
                    simulation_frame += update_count;
                }
                for (update = 0; update < update_count; ++update) {
                    if (actions.choice_move || actions.interact_pressed)
                        platform_handle_dialogue_input(&world, &actions);
                    world_update(&world, &actions);
                    if (world_dialogue_is_cutscene(&world)) {
                        begin_world_cutscene(&world);
                        cutscene_from_world = 1;
                        mode = APPLICATION_CUTSCENE;
                        break;
                    }
                    /* Held movement applies to catch-up updates, but button
                     * and menu edges must only be consumed once. */
                    consume_action_edges(&actions);
                }
            }
        } else if (mode == APPLICATION_TITLE) {
            menu_choice = moved_choice(menu_choice, actions.choice_move, 4);
            if (actions.interact_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CONFIRM);
                if (menu_choice == 0) {
                    platform_stop_audio();
                    world_initialize(&world);
                    world_seed_random(&world, platform_random_seed());
                    platform_begin_name_entry();
                    mode = APPLICATION_NAME_ENTRY;
                } else if (menu_choice == 1) {
                    storage_result = platform_query_save_slots(slot_states);
                    slot_choice = 0;
                    mode = APPLICATION_LOAD_FROM_TITLE;
                } else if (menu_choice == 2) {
                    language_choice = world_language();
                    storage_result = PLATFORM_STORAGE_OK;
                    mode = APPLICATION_LANGUAGE;
                } else {
                    achievement_choice = 0;
                    achievement_return_mode = APPLICATION_TITLE;
                    mode = APPLICATION_ACHIEVEMENTS;
                }
            }
        } else if (mode == APPLICATION_NAME_ENTRY) {
            if (platform_update_name_entry(&world, &actions)) {
                world_set_player_name(&world, world.player_name);
                platform_invalidate_world();
                simulation_frame = platform_frame_counter();
                if (generated_runtime_new_game_cutscene >= 0) {
                    int dialogue = generated_runtime_new_game_cutscene;
                    int start_node =
                        generated_runtime_dialogues[dialogue].starts[0].node;
                    platform_begin_cutscene(dialogue, start_node);
                    cutscene_from_world = 0;
                    cutscene_to_title = 0;
                    mode = APPLICATION_CUTSCENE;
                } else {
                    mode = APPLICATION_PLAYING;
                }
            }
        } else if (mode == APPLICATION_LANGUAGE) {
            language_choice = moved_choice(
                language_choice, actions.choice_move,
                generated_runtime_language_count);
            if (actions.cancel_pressed || actions.menu_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CANCEL);
                menu_choice = 2;
                mode = APPLICATION_TITLE;
            } else if (actions.interact_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CONFIRM);
                world_set_language(language_choice);
                storage_result = platform_store_language(language_choice);
                platform_invalidate_world();
                platform_begin_menu();
                menu_choice = 2;
                mode = APPLICATION_TITLE;
            }
        } else if (mode == APPLICATION_ACHIEVEMENTS) {
            if (GENERATED_RUNTIME_ACHIEVEMENT_COUNT > 0)
                achievement_choice = moved_choice(achievement_choice, actions.choice_move,
                                                  GENERATED_RUNTIME_ACHIEVEMENT_COUNT);
            if (actions.cancel_pressed || actions.menu_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CANCEL);
                platform_begin_menu();
                menu_choice = 3;
                mode = achievement_return_mode;
            }
        } else if (mode == APPLICATION_CUTSCENE) {
            if (!cutscene_to_title)
                achievements_event(world.achievement_progress, 0,
                                   cutscene_from_world ? world.dialogue : generated_runtime_new_game_cutscene,
                                   platform_cutscene_node(), -1);
            if (platform_update_cutscene(&actions)) {
                if (cutscene_from_world) {
                    int finished_credits = world.dialogue == GENERATED_DIALOGUE_EXTRO_CREDITS;
                    world_finish_cutscene(&world, platform_cutscene_node());
                    if (finished_credits) {
                        platform_invalidate_world();
                        platform_stop_audio();
                        storage_result = platform_query_save_slots(slot_states);
                        menu_choice = 0;
                        cutscene_from_world = 0;
                        mode = APPLICATION_TITLE;
                        platform_play_music_track(generated_runtime_title_music);
                    } else if (world_dialogue_is_cutscene(&world)) {
                        begin_world_cutscene(&world);
                    } else {
                        platform_invalidate_world();
                        simulation_frame = platform_frame_counter();
                        mode = APPLICATION_PLAYING;
                    }
                } else if (cutscene_to_title) {
                    cutscene_to_title = 0;
                    platform_begin_menu();
                    mode = APPLICATION_TITLE;
                } else {
                    platform_stop_audio();
                    platform_invalidate_world();
                    simulation_frame = platform_frame_counter();
                    mode = APPLICATION_PLAYING;
                }
            }
        } else if (mode == APPLICATION_PAUSED) {
            menu_choice = moved_choice(menu_choice, actions.choice_move, 5);
            if (actions.interact_pressed)
                platform_play_ui_sound(WORLD_UI_SOUND_CONFIRM);
            else if (actions.menu_pressed || actions.cancel_pressed)
                platform_play_ui_sound(WORLD_UI_SOUND_CANCEL);
            if (actions.menu_pressed || actions.cancel_pressed ||
                (actions.interact_pressed && menu_choice == 0)) {
                platform_invalidate_world();
                simulation_frame = platform_frame_counter();
                mode = APPLICATION_PLAYING;
            } else if (actions.interact_pressed && menu_choice == 1) {
                storage_result = platform_query_save_slots(slot_states);
                slot_choice = 0;
                mode = APPLICATION_SAVE_FROM_PAUSE;
            } else if (actions.interact_pressed && menu_choice == 2) {
                storage_result = platform_query_save_slots(slot_states);
                slot_choice = 0;
                mode = APPLICATION_LOAD_FROM_PAUSE;
            } else if (actions.interact_pressed && menu_choice == 3) {
                achievement_choice = 0;
                achievement_return_mode = APPLICATION_PAUSED;
                mode = APPLICATION_ACHIEVEMENTS;
            } else if (actions.interact_pressed && menu_choice == 4) {
                platform_stop_audio();
                storage_result = platform_query_save_slots(slot_states);
                menu_choice = 0;
                mode = APPLICATION_TITLE;
                platform_play_music_track(generated_runtime_title_music);
            }
        } else {
            int from_title = mode == APPLICATION_LOAD_FROM_TITLE;
            int saving = mode == APPLICATION_SAVE_FROM_PAUSE;
            slot_choice = moved_choice(slot_choice, actions.choice_move,
                                       PLATFORM_SAVE_SLOT_COUNT);
            if (actions.cancel_pressed || actions.menu_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CANCEL);
                storage_result = PLATFORM_STORAGE_OK;
                if (from_title) {
                    menu_choice = 1;
                    mode = APPLICATION_TITLE;
                } else {
                    menu_choice = saving ? 1 : 2;
                    mode = APPLICATION_PAUSED;
                }
            } else if (actions.interact_pressed) {
                platform_play_ui_sound(WORLD_UI_SOUND_CONFIRM);
                if (saving) {
                    int query_result;
                    storage_result = platform_save_slot(&world, slot_choice);
                    query_result = platform_query_save_slots(slot_states);
                    if (storage_result == PLATFORM_STORAGE_SAVED &&
                        query_result != PLATFORM_STORAGE_OK)
                        storage_result = query_result;
                } else {
                    storage_result = platform_load_slot(&world, slot_choice);
                    if (storage_result == PLATFORM_STORAGE_OK) {
                        world_set_player_name(&world, world.player_name);
                        platform_invalidate_world();
                        simulation_frame = platform_frame_counter();
                        if (world_dialogue_is_cutscene(&world)) {
                            begin_world_cutscene(&world);
                            cutscene_from_world = 1;
                            mode = APPLICATION_CUTSCENE;
                        } else {
                            mode = APPLICATION_PLAYING;
                        }
                    }
                }
            }
        }

        achievements_set_active(mode == APPLICATION_PLAYING ||
                                (mode == APPLICATION_CUTSCENE && !cutscene_to_title));
        if (achievement_notice_update(platform_frame_counter(), achievement_ram[3])) {
            ++world.visual_revision;
            platform_invalidate_world();
        }
        if (achievement_store_retry > 0)
            --achievement_store_retry;
        if (stored_achievements != achievements_unlocked() && achievement_store_retry == 0) {
            if (platform_store_achievements(achievements_unlocked()) == PLATFORM_STORAGE_OK)
                stored_achievements = achievements_unlocked();
            else
                achievement_store_retry = 60;
        }

        if (mode == APPLICATION_PLAYING) {
            platform_update_audio(&world);
            platform_render_world(&world);
        } else if (mode == APPLICATION_CUTSCENE) {
            platform_render_cutscene();
        } else if (mode == APPLICATION_TITLE) {
            platform_render_title_menu(menu_choice, storage_result);
        } else if (mode == APPLICATION_LANGUAGE) {
            platform_render_language_menu(language_choice);
        } else if (mode == APPLICATION_NAME_ENTRY) {
            platform_render_name_entry(&world);
        } else if (mode == APPLICATION_PAUSED) {
            platform_render_pause_menu(menu_choice, storage_result);
        } else if (mode == APPLICATION_ACHIEVEMENTS) {
            platform_render_achievements(achievement_choice);
        } else {
            platform_render_slot_menu(mode == APPLICATION_LOAD_FROM_TITLE,
                                      mode == APPLICATION_SAVE_FROM_PAUSE,
                                      slot_choice, slot_states, storage_result);
        }
        platform_present();
    }
}
