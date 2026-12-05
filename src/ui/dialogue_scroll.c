/* Step through wrapped dialogue lines before moving response focus. */
#include "ui/dialogue_scroll.h"

/* Check whether the edge of a response approached in this direction is readable. */
static int target_visible(struct ui_dialogue_span target, int direction,
                          int offset, int viewport, int line_height)
{
    int line_top = direction > 0 ? target.top : target.bottom - line_height;
    return target.bottom > target.top && line_top >= offset &&
           line_top + line_height <= offset + viewport;
}

/* Check whether scrolling has reached the edge of the current response. */
static int current_edge_reached(struct ui_dialogue_span current, int direction,
                                int offset, int viewport)
{
    return current.bottom <= current.top ||
           (direction > 0 ? current.bottom <= offset + viewport : current.top >= offset);
}

void ui_dialogue_scroll_begin(struct ui_dialogue_scroll *view, int viewport, int line_height,
                              struct ui_dialogue_span first)
{
    view->offset = 0;
    view->choice = target_visible(first, 1, 0, viewport, line_height) ? 0 : -1;
}

void ui_dialogue_scroll_move(struct ui_dialogue_scroll *view, int direction, int viewport,
                             int content_height, int line_height, int choice_count,
                             struct ui_dialogue_span current, struct ui_dialogue_span target)
{
    int maximum = content_height - viewport;
    int next_choice = view->choice + direction;
    int offset = view->offset;

    if (maximum <= 0 || direction == 0)
        return;
    if (current_edge_reached(current, direction, offset, viewport) &&
        target_visible(target, direction, offset, viewport, line_height)) {
        view->choice = next_choice;
        return;
    }

    offset += direction * line_height * (choice_count > 0 ? 2 : 1);
    if (offset > maximum)
        offset = maximum;
    if (offset < 0)
        offset = 0;
    view->offset = offset;

    if (current_edge_reached(current, direction, offset, viewport) &&
        target_visible(target, direction, offset, viewport, line_height)) {
        view->choice = next_choice;
    } else if (direction < 0 && view->choice == 0 &&
               !target_visible(current, 1, offset, viewport, line_height) &&
               current.top >= offset) {
        /* The first response has moved below the viewport, into the prompt. */
        view->choice = -1;
    }
}
