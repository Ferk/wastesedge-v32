/* Check soundtrack completion behavior and save compatibility. */
#include <assert.h>
#include "content_ids.h"
#include "engine/savegame.h"

/* Preserve the rotation while the room theme or a cinematic takes over. */
int main(void)
{
    struct world_state world;
    struct world_state loaded;
    int payload[SAVEGAME_MAX_WORDS];
    int count;
    int first = GENERATED_MUSIC_REDWYNE_THEME;
    int second = GENERATED_MUSIC_WASTES_EDGE_VARIATION;
    int room = GENERATED_MUSIC_WASTES_EDGE_SILVERHAIR;

    world_initialize(&world);
    world.music_track = first;
    assert(!generated_runtime_music[first].loop);
    assert(!generated_runtime_music[second].loop);
    assert(!generated_runtime_music[room].loop);
    assert(world_gameplay_music_finished(&world, first) == second);
    assert(world.music_track == second);

    world.scene_index = GENERATED_SCENE_REDWYNE_SILVERHAIR_ROOM;
    assert(world_gameplay_music_finished(&world, second) == room);
    assert(world_gameplay_music_finished(&world, room) == room);
    assert(world.music_track == second);
    world.scene_index = GENERATED_SCENE_REDWYNE_EXTERIOR;
    assert(world_gameplay_music_finished(&world, room) == first);
    assert(world_gameplay_music_finished(&world, GENERATED_MUSIC_TITLE_THEME) < 0);

    world.dialogue = GENERATED_DIALOGUE_INTRO_CUTSCENE;
    assert(world_gameplay_music_finished(&world, first) < 0);
    world_initialize(&world);
    world.music_track = GENERATED_MUSIC_EXTRO_CONFESSION;
    assert(world_gameplay_music_finished(&world, world.music_track) < 0);

    world.music_track = first;
    count = savegame_encode(&world, payload, SAVEGAME_MAX_WORDS);
    assert(count > 0);
    assert(generated_runtime_previous_save_fingerprint != 0);
    payload[1] = (int)generated_runtime_previous_save_fingerprint;
    assert(savegame_decode(&loaded, payload, count));
    assert(loaded.music_track == first);

    assert(world_gameplay_music_finished(&world, first) == second);
    count = savegame_encode(&world, payload, SAVEGAME_MAX_WORDS);
    assert(count > 0 && savegame_decode(&loaded, payload, count));
    assert(loaded.music_track == second);
    return 0;
}
