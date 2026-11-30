#ifndef DISPLAY_PROTOCOL_H
#define DISPLAY_PROTOCOL_H

#include <stdint.h>
#include <sys/types.h>

#define CTRL_MSG_CONSUMER_HELLO  1
#define CTRL_MSG_PRODUCER_HELLO  2
#define CTRL_MSG_SCREEN_INFO     7
#define CTRL_MSG_REJECT          8
#define CTRL_MSG_PICKUP_FDS      9
#define CTRL_MSG_FDS_READY      10

#define DATA_MSG_BUF_READY       100
#define DATA_MSG_REFRESH_DONE    101
#define DATA_MSG_INPUT_EVENT     102
#define DATA_MSG_OUTPUT_EVENT    103
#define DATA_MSG_INPUT_EXTEND_FDS  104
#define DATA_MSG_BUFS_READY      200

#define MAX_BUFS 8

struct ctrl_msg {
    uint32_t type;
    uint32_t size;
    uint8_t  payload[];
} __attribute__((packed));

struct data_msg {
    uint32_t type;
    uint32_t size;
    uint8_t  payload[];
} __attribute__((packed));

struct screen_info {
    uint32_t width;
    uint32_t height;
    uint32_t format;
    uint32_t refresh;
} __attribute__((packed));

struct buf_info {
    uint32_t stride;
    uint32_t width;
    uint32_t height;
    uint32_t format;
    uint64_t modifier;
    uint32_t offset;
} __attribute__((packed));

#define INPUT_TYPE_TOUCH              1
#define INPUT_TYPE_KEY                2
#define INPUT_TYPE_POINTER_MOTION     3
#define INPUT_TYPE_POINTER_BUTTON     4
#define INPUT_TYPE_POINTER_AXIS       5
#define INPUT_TYPE_TOUCH_FRAME        6
#define INPUT_TYPE_DISPLAY_REFRESH    7
#define INPUT_TYPE_CLIPBOARD          8
#define INPUT_TYPE_TEXT_INPUT         9
#define INPUT_TYPE_ACTION            10
#define INPUT_TYPE_RESOURCE          11
#define INPUT_TYPE_RESOURCE_INVALID  12

/* Portal wire-protocol extensions (matching Portal src/android/anland/protocol.rs) */
#define INPUT_TYPE_POINTER_AXIS_FINGER 13
#define INPUT_TYPE_POINTER_AXIS_STOP   14
#define INPUT_TYPE_TABLET_TOOL_AXES    15
#define INPUT_TYPE_TABLET_TOOL         16
#define INPUT_TYPE_POINTER_PINCH       17
#define INPUT_TYPE_EVENT_TIME          18
#define INPUT_TYPE_DISPLAY_TRANSFORM   19

#define TABLET_TOOL_IN_PROXIMITY (1u << 0)
#define TABLET_TOOL_TIP_DOWN     (1u << 1)
#define TABLET_TOOL_ERASER       (1u << 2)
#define TABLET_TOOL_BUTTON1      (1u << 3)
#define TABLET_TOOL_BUTTON2      (1u << 4)

#define PINCH_BEGIN  0
#define PINCH_UPDATE 1
#define PINCH_END    2
#define PINCH_CANCEL 3

#define DISPLAY_TRANSFORM_NORMAL 0
#define DISPLAY_TRANSFORM_90     1
#define DISPLAY_TRANSFORM_180    2
#define DISPLAY_TRANSFORM_270    3

/* Render-done byte on the fence channel. */
#define REFRESH_DONE_RENDERED 0
#define REFRESH_DONE_SKIPPED  1

#define SERVICE_TYPE_CAMERA 1

#define INPUT_ACTION_DOWN    0
#define INPUT_ACTION_UP      1
#define INPUT_ACTION_MOVE    2

struct InputEvent {
    uint32_t type;
    union {
        struct {
            int32_t  action;
            float    x;
            float    y;
            int32_t  pointer_id;
        } touch;
        struct {
            int32_t  action;
            int32_t  keycode;
        } key;
        struct {
            float    x;
            float    y;
            float    dx;
            float    dy;
        } pointer_motion;
        struct {
            uint32_t button;
            int32_t  pressed;
        } pointer_button;
        struct {
            uint32_t axis;
            float    value;
            int32_t  discrete;
        } pointer_axis;
        struct {
            float    tilt_x;
            float    tilt_y;
            float    distance;
            uint32_t reserved;
        } tablet_axes;
        struct {
            float    x;
            float    y;
            float    pressure;
            uint32_t flags;
        } tablet_tool;
        struct {
            uint32_t phase;
            float    scale;
        } pointer_pinch;
        struct {
            uint32_t lo;
            uint32_t hi;
        } event_time;
        struct {
            uint32_t refresh_mhz;
        } display;
        struct {
            uint32_t transform;
        } display_transform;
        struct {
            uint32_t size;
        } clipboard;
        struct {
            uint32_t size;
        } text_input;
        struct {
            uint32_t action;
            int32_t  value;
        } input_action;
        struct {
            uint32_t type;
            uint32_t fdnum;
        } resource;
        struct {
            uint32_t padding[4];
        };
    };
} __attribute__((packed));

struct OutputEvent {
    uint32_t type;
    union {
        struct {
            uint32_t size;
        } clipboard;
        struct {
            uint32_t type;
            uint32_t args[3];
        } resources_request;
        struct {
            uint32_t var;
            uint32_t value;
        } set_consumer_var;
        struct {
            pid_t pid;
            uint8_t flags;
        } scheduling;
        struct {
            uint32_t padding[4];
        };
    };
} __attribute__((packed));

#define OUTPUT_TYPE_CLIPBOARD         1
#define OUTPUT_TYPE_RESOURCES_REQUEST 2
#define OUTPUT_TYPE_SET_CONSUMER_VAR  3
#define OUTPUT_TYPE_SCHEDULING        4

#define SCHEDULING_FLAG_SETTREE 0x01
#define SCHEDULING_FLAG_ON      0x02

#define CONSUMER_VAR_CAPTURE_MOUSE 1

#define AUDIO_MSG_FORMAT 1
#define AUDIO_MSG_PCM    2
#define AUDIO_MSG_SHM    3
#define AUDIO_MSG_SHM_FD 4

#define AUDIO_FORMAT_S16LE  0
#define AUDIO_ROLE_PLAYBACK 0
#define AUDIO_ROLE_CAPTURE  1

struct audio_format {
    uint32_t rate;
    uint32_t channels;
    uint32_t format;
    uint32_t role;
    uint32_t quantum;
} __attribute__((packed));

struct audio_msg {
    uint32_t type;
    uint32_t size;
} __attribute__((packed));

#endif
