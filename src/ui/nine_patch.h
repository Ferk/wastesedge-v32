/* Pixel geometry shared by renderers that draw nine-patch images. */
#ifndef WASTESEDGE_UI_NINE_PATCH_H
#define WASTESEDGE_UI_NINE_PATCH_H

struct ui_nine_patch_axis {
    int source[4];
    int destination[4];
};

/* Find the four slice boundaries along one axis of an image and window. */
void ui_nine_patch_layout_axis(struct ui_nine_patch_axis *axis, int source_size,
                               int destination_size, int start, int end);

#endif
