/* Navigation through a vertically clipped prompt and its responses. */
#ifndef WASTESEDGE_UI_DIALOGUE_SCROLL_H
#define WASTESEDGE_UI_DIALOGUE_SCROLL_H

struct ui_dialogue_span {
    int top, bottom;
};

struct ui_dialogue_scroll {
    int offset;
    int choice;
};

/* Start at the prompt with focus on the first response if its first line fits. */
void ui_dialogue_scroll_begin(struct ui_dialogue_scroll *view, int viewport, int line_height,
                              struct ui_dialogue_span first);
/* Move toward the target response, revealing text on the way. Empty spans
 * represent the prompt or the absence of another response in that direction. */
void ui_dialogue_scroll_move(struct ui_dialogue_scroll *view, int direction, int viewport,
                             int content_height, int line_height, int choice_count,
                             struct ui_dialogue_span current, struct ui_dialogue_span target);

#endif
