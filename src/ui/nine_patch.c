/* Nine-patch slice boundaries for native-size corners and stretchable centers. */
#include "ui/nine_patch.h"

/* Keep edge thickness at native size, shrinking both edges if space runs out. */
void ui_nine_patch_layout_axis(struct ui_nine_patch_axis *axis, int source_size,
                               int destination_size, int start, int end)
{
    int edge_size = start + end;
    axis->source[0] = 0;
    axis->source[1] = start;
    axis->source[2] = source_size - end;
    axis->source[3] = source_size;
    if (destination_size < edge_size) {
        start = destination_size * start / edge_size;
        end = destination_size - start;
    }
    axis->destination[0] = 0;
    axis->destination[1] = start;
    axis->destination[2] = destination_size - end;
    axis->destination[3] = destination_size;
}
