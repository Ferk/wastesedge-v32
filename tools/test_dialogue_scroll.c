/* Exercise line scrolling and focus changes with content taller than the viewport. */
#include <assert.h>
#include "ui/dialogue_scroll.h"

/* Text without choices moves by one line in either direction and resets. */
static void check_text_only(void)
{
    struct ui_dialogue_scroll view;
    struct ui_dialogue_span empty = { 0, 0 };
    int step;
    ui_dialogue_scroll_begin(&view, 100, 20, empty);
    for (step = 1; step <= 7; ++step) {
        ui_dialogue_scroll_move(&view, 1, 100, 240, 20, 0, empty, empty);
        assert(view.offset == step * 20 && view.choice == -1);
    }
    ui_dialogue_scroll_move(&view, 1, 100, 240, 20, 0, empty, empty);
    assert(view.offset == 140);
    for (step = 6; step >= 0; --step) {
        ui_dialogue_scroll_move(&view, -1, 100, 240, 20, 0, empty, empty);
        assert(view.offset == step * 20);
    }
    ui_dialogue_scroll_move(&view, -1, 100, 240, 20, 0, empty, empty);
    assert(view.offset == 0);
    view.offset = 100;
    ui_dialogue_scroll_begin(&view, 100, 20, empty);
    assert(view.offset == 0 && view.choice == -1);
}

/* Check that each response is selected at the edge reached by scrolling. */
static void check_long_choices(void)
{
    struct ui_dialogue_scroll view;
    struct ui_dialogue_span empty = { 0, 0 };
    struct ui_dialogue_span first = { 230, 390 };
    struct ui_dialogue_span second = { 395, 415 };
    int step;
    ui_dialogue_scroll_begin(&view, 100, 20, first);
    assert(view.offset == 0 && view.choice == -1);
    for (step = 1; step < 4; ++step) {
        ui_dialogue_scroll_move(&view, 1, 100, 415, 20, 2, empty, first);
        assert(view.offset == step * 40 && view.choice == -1);
    }
    ui_dialogue_scroll_move(&view, 1, 100, 415, 20, 2, empty, first);
    assert(view.offset == 190 && view.choice == 0);
    for (step = 5; step < 8; ++step) {
        ui_dialogue_scroll_move(&view, 1, 100, 415, 20, 2, first, second);
        assert(view.offset == step * 40 + 30 && view.choice == 0);
    }
    ui_dialogue_scroll_move(&view, 1, 100, 415, 20, 2, first, second);
    assert(view.offset == 315 && view.choice == 1);
    ui_dialogue_scroll_move(&view, 1, 100, 415, 20, 2, second, empty);
    assert(view.offset == 315 && view.choice == 1);

    ui_dialogue_scroll_move(&view, -1, 100, 415, 20, 2, second, first);
    assert(view.offset == 315 && view.choice == 0);
    for (step = 0; step < 4; ++step) {
        ui_dialogue_scroll_move(&view, -1, 100, 415, 20, 2, first, empty);
        assert(view.offset == 275 - step * 40 && view.choice == 0);
    }
    ui_dialogue_scroll_move(&view, -1, 100, 415, 20, 2, first, empty);
    assert(view.offset == 115 && view.choice == -1);
    for (step = 0; step < 3; ++step)
        ui_dialogue_scroll_move(&view, -1, 100, 415, 20, 2, empty, empty);
    assert(view.offset == 0 && view.choice == -1);
}

/* Reveal a short response in full when focus moves without first scrolling. */
static void check_short_choice_preview(void)
{
    struct ui_dialogue_scroll view = { 0, 0 };
    struct ui_dialogue_span first = { 55, 75 };
    struct ui_dialogue_span second = { 80, 120 };
    ui_dialogue_scroll_move(&view, 1, 100, 120, 20, 2, first, second);
    assert(view.choice == 1 && view.offset == 20);
}

/* Up reads the start of an oversized current response before changing focus. */
static void check_long_second_choice(void)
{
    struct ui_dialogue_scroll view = { 197, 1 };
    struct ui_dialogue_span first = { 12, 72 };
    struct ui_dialogue_span second = { 77, 297 };
    ui_dialogue_scroll_move(&view, -1, 100, 297, 20, 2, second, first);
    assert(view.offset == 157 && view.choice == 1);
    ui_dialogue_scroll_move(&view, -1, 100, 297, 20, 2, second, first);
    assert(view.offset == 117 && view.choice == 1);
    ui_dialogue_scroll_move(&view, -1, 100, 297, 20, 2, second, first);
    assert(view.offset == 77 && view.choice == 1);
    ui_dialogue_scroll_move(&view, -1, 100, 297, 20, 2, second, first);
    assert(view.offset == 37 && view.choice == 0);
}

/* Run the text-only and response navigation checks. */
int main(void)
{
    check_text_only();
    check_long_choices();
    check_short_choice_preview();
    check_long_second_choice();
    return 0;
}
