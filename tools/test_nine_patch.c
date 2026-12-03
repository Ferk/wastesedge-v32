/* Check that nine-patch geometry covers each axis without seams or overlap. */
#include <assert.h>
#include "ui/nine_patch.h"

/* Exercise native-size borders, exact fits, and undersized destinations. */
int main(void)
{
    struct ui_nine_patch_axis axis;
    ui_nine_patch_layout_axis(&axis, 9, 620, 4, 4);
    assert(axis.source[0] == 0 && axis.source[1] == 4);
    assert(axis.source[2] == 5 && axis.source[3] == 9);
    assert(axis.destination[0] == 0 && axis.destination[1] == 4);
    assert(axis.destination[2] == 616 && axis.destination[3] == 620);

    ui_nine_patch_layout_axis(&axis, 13, 9, 3, 6);
    assert(axis.destination[1] == 3 && axis.destination[2] == 3);

    ui_nine_patch_layout_axis(&axis, 13, 6, 3, 6);
    assert(axis.source[1] == 3 && axis.source[2] == 7);
    assert(axis.destination[1] == 2 && axis.destination[2] == 2);
    assert(axis.destination[3] == 6);

    ui_nine_patch_layout_axis(&axis, 9, 50, 0, 2);
    assert(axis.destination[1] == 0 && axis.destination[2] == 48);
    return 0;
}
