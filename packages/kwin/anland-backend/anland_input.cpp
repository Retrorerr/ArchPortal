/*
    KWin - the KDE window manager
    This file is part of the KDE project.

    SPDX-License-Identifier: GPL-2.0-or-later
*/
#include "anland_input.h"
#include "anland_backend.h"
#include "anland_logging.h"

#include "common/protocol.h"
#include "wayland/seat.h"
#include "wayland/surface.h"
#include "wayland/tablet_v2.h"
#include "wayland_server.h"

#include <KSharedConfig>
#include <QDBusConnection>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <utility>

namespace KWin
{

static std::chrono::microseconds now()
{
    return std::chrono::duration_cast<std::chrono::microseconds>(
        std::chrono::steady_clock::now().time_since_epoch());
}

static std::optional<std::chrono::microseconds> s_eventTime;
static std::chrono::microseconds s_lastEventTime{0};
static constexpr std::chrono::microseconds MaxEventAge = std::chrono::milliseconds(100);

void setAnlandEventTime(std::optional<std::chrono::nanoseconds> time)
{
    if (time) {
        s_eventTime = std::chrono::duration_cast<std::chrono::microseconds>(*time);
    } else {
        s_eventTime.reset();
    }
}

static std::chrono::microseconds eventTime()
{
    const auto current = now();
    auto time = s_eventTime.value_or(current);
    s_eventTime.reset();
    if (time > current || current - time > MaxEventAge) {
        time = current;
    }
    time = std::max(time, s_lastEventTime);
    s_lastEventTime = time;
    return time;
}

static constexpr qreal FingerScrollGain = 0.1;
static constexpr qreal DefaultX11ScrollFactor = 0.5;

using namespace std::chrono_literals;
static constexpr std::chrono::microseconds FlingSampleWindow = 100ms;
static constexpr std::chrono::microseconds FlingMaxIdle = 50ms;
static constexpr std::chrono::milliseconds FlingIdleInterval = 25ms;
static constexpr qreal FlingTimeConstant = 0.325;
static constexpr qreal FlingMinSpeed = 150;
static constexpr qreal FlingStopSpeed = 20;
static constexpr qreal FlingMaxSpeed = 8000;
static constexpr qreal FlingCancelMotion = 3;

static bool pointerOverXwayland()
{
    if (!waylandServer()) {
        return false;
    }
    SeatInterface *seat = waylandServer()->seat();
    SurfaceInterface *surface = seat ? seat->focusedPointerSurface() : nullptr;
    return surface && surface->client() == waylandServer()->xWaylandConnection();
}

AnlandInputDevice::AnlandInputDevice(QObject *parent)
    : InputDevice(parent)
{
    const auto config = KSharedConfig::openConfig(QStringLiteral("kcminputrc"));
    m_config = config->group(QStringLiteral("Libinput"))
                   .group(QStringLiteral("0"))
                   .group(QStringLiteral("0"))
                   .group(name());
    m_naturalScroll = m_config.readEntry("NaturalScroll", false);
    m_scrollFactor = m_config.readEntry("ScrollFactor", 1.0);

    m_flingTimer.setTimerType(Qt::PreciseTimer);
    m_flingTimer.setSingleShot(true);
    m_flingTimer.setInterval(FlingIdleInterval);
    connect(&m_flingTimer, &QTimer::timeout, this, &AnlandInputDevice::flingStep);

    const bool registered = QDBusConnection::sessionBus().registerObject(
        QStringLiteral("/org/kde/KWin/InputDevice/") + sysName(),
        QStringLiteral("org.kde.KWin.InputDevice"),
        this,
        QDBusConnection::ExportAllProperties);
    qCInfo(KWIN_ANLAND) << "Portal Touchpad input device registered:" << registered
                        << "naturalScroll:" << m_naturalScroll << "scrollFactor:" << m_scrollFactor;
}

AnlandInputDevice::~AnlandInputDevice()
{
    QDBusConnection::sessionBus().unregisterObject(
        QStringLiteral("/org/kde/KWin/InputDevice/") + sysName());
}

QString AnlandInputDevice::name() const
{
    return QStringLiteral("Portal Touchpad");
}

QString AnlandInputDevice::sysName() const
{
    return QStringLiteral("portal_touchpad");
}

bool AnlandInputDevice::isEnabled() const { return m_enabled; }
void AnlandInputDevice::setEnabled(bool enabled) { m_enabled = enabled; }
LEDs AnlandInputDevice::leds() const { return LEDs(); }
void AnlandInputDevice::setLeds(LEDs) {}
bool AnlandInputDevice::isKeyboard() const { return true; }
bool AnlandInputDevice::isPointer() const { return true; }
bool AnlandInputDevice::isTouchpad() const { return true; }
bool AnlandInputDevice::isTouch() const { return true; }
bool AnlandInputDevice::isTabletTool() const { return false; }
bool AnlandInputDevice::isTabletPad() const { return false; }
bool AnlandInputDevice::isTabletModeSwitch() const { return false; }
bool AnlandInputDevice::isLidSwitch() const { return false; }

bool AnlandInputDevice::falseValue() const { return false; }
bool AnlandInputDevice::trueValue() const { return true; }
int AnlandInputDevice::zeroValue() const { return 0; }
quint32 AnlandInputDevice::zeroUnsignedValue() const { return 0; }
qreal AnlandInputDevice::zeroRealValue() const { return 0; }
bool AnlandInputDevice::isNaturalScroll() const { return m_naturalScroll; }

void AnlandInputDevice::setNaturalScroll(bool enabled)
{
    if (m_naturalScroll == enabled) {
        return;
    }
    m_naturalScroll = enabled;
    m_config.writeEntry("NaturalScroll", enabled);
    m_config.sync();
    Q_EMIT naturalScrollChanged();
}

qreal AnlandInputDevice::scrollFactor() const { return m_scrollFactor; }

void AnlandInputDevice::setScrollFactor(qreal factor)
{
    if (m_scrollFactor == factor) {
        return;
    }
    m_scrollFactor = factor;
    m_config.writeEntry("ScrollFactor", factor);
    m_config.sync();
    Q_EMIT scrollFactorChanged();
}

void AnlandInputDevice::pointerMotionAbsolute(const QPointF &position)
{
    Q_EMIT InputDevice::pointerMotionAbsolute(position, eventTime(), this);
    Q_EMIT InputDevice::pointerFrame(this);
}

void AnlandInputDevice::pointerMotion(const QPointF &pos, const QPointF &delta, const QPointF &deltaUnaccel)
{
    const auto time = eventTime();
    if (m_flinging) {
        m_flingMotion += std::hypot(delta.x(), delta.y());
        if (m_flingMotion > FlingCancelMotion) {
            cancelFling();
        }
    }
    Q_EMIT InputDevice::pointerMotion(delta, deltaUnaccel, time, this);
    Q_EMIT InputDevice::pointerMotionAbsolute(pos, time, this);
    Q_EMIT InputDevice::pointerFrame(this);
}

void AnlandInputDevice::pointerButton(quint32 button, bool pressed)
{
    cancelFling();
    Q_EMIT pointerButtonChanged(button,
                                pressed ? PointerButtonState::Pressed : PointerButtonState::Released,
                                eventTime(), this);
    Q_EMIT InputDevice::pointerFrame(this);
}

void AnlandInputDevice::pointerAxis(PointerAxis axis, qreal delta, qint32 deltaV120)
{
    cancelFling();
    const PointerAxisSource source =
        deltaV120 != 0 ? PointerAxisSource::Wheel : PointerAxisSource::Continuous;
    Q_EMIT pointerAxisChanged(axis, delta, deltaV120, source, false, false, eventTime(), this);
    Q_EMIT InputDevice::pointerFrame(this);
}

void AnlandInputDevice::pointerAxisFinger(PointerAxis axis, qreal delta)
{
    if (!m_fingerScrolling) {
        m_fingerScrolling = true;
        m_config.config()->reparseConfiguration();
        m_x11ScrollFactor = m_config.readEntry("X11ScrollFactor", DefaultX11ScrollFactor);
    }
    m_scrollGain = m_scrollFactor * FingerScrollGain * (pointerOverXwayland() ? m_x11ScrollFactor : 1.0);
    if (m_naturalScroll) {
        delta = -delta;
    }
    cancelFling();
    const auto time = eventTime();
    while (!m_scrollSamples.empty() && time - m_scrollSamples.front().time > FlingSampleWindow * 2) {
        m_scrollSamples.pop_front();
    }
    m_scrollSamples.push_back({time, axis, delta});
    qreal &carry = axis == PointerAxis::Vertical ? m_scrollCarry.ry() : m_scrollCarry.rx();
    const qreal wanted = delta * m_scrollGain + carry;
    const qreal value = std::trunc(wanted * 12) / 12;
    carry = wanted - value;
    if (value != 0) {
        Q_EMIT pointerAxisChanged(axis, value, 0, PointerAxisSource::Finger, m_naturalScroll, false, time, this);
        Q_EMIT InputDevice::pointerFrame(this);
    }
}

void AnlandInputDevice::pointerAxisStop(PointerAxis axis)
{
    const auto time = eventTime();
    Q_EMIT pointerAxisChanged(axis, 0, 0, PointerAxisSource::Finger, false, false, time, this);
    Q_EMIT InputDevice::pointerFrame(this);
    m_fingerScrolling = false;
    m_scrollCarry = QPointF();
    const bool scrolled = std::any_of(m_scrollSamples.cbegin(), m_scrollSamples.cend(), [axis](const ScrollSample &sample) {
        return sample.axis == axis;
    });
    if (scrolled) {
        startFling(axis, time);
    } else if (time - m_flingStart > FlingMaxIdle) {
        cancelFling();
    }
}

void AnlandInputDevice::startFling(PointerAxis axis, std::chrono::microseconds time)
{
    qreal speed = 0;
    const auto latest = std::find_if(m_scrollSamples.rbegin(), m_scrollSamples.rend(), [axis](const ScrollSample &sample) {
        return sample.axis == axis;
    });
    if (latest != m_scrollSamples.rend() && time - latest->time <= FlingMaxIdle) {
        std::chrono::microseconds oldest = latest->time;
        for (const ScrollSample &sample : m_scrollSamples) {
            if (sample.axis == axis && latest->time - sample.time <= FlingSampleWindow) {
                oldest = std::min(oldest, sample.time);
            }
        }
        qreal distance = 0;
        for (const ScrollSample &sample : m_scrollSamples) {
            if (sample.axis == axis && sample.time > oldest) {
                distance += sample.delta;
            }
        }
        const qreal span = std::chrono::duration<qreal>(latest->time - oldest).count();
        if (span > 0) {
            speed = std::clamp(distance / span, -FlingMaxSpeed, FlingMaxSpeed);
        }
    }
    std::erase_if(m_scrollSamples, [axis](const ScrollSample &sample) {
        return sample.axis == axis;
    });
    if (std::abs(speed) < FlingMinSpeed || !pointerOverXwayland()) {
        return;
    }
    if (axis == PointerAxis::Vertical) {
        m_flingVelocity.setY(speed);
    } else {
        m_flingVelocity.setX(speed);
    }
    if (!m_flinging) {
        m_flinging = true;
        m_flingStart = time;
        m_flingLastStep = now();
        m_flingMotion = 0;
        m_flingTimer.start();
    }
}

void AnlandInputDevice::outputFrame()
{
    if (m_flinging) {
        flingStep();
    }
}

void AnlandInputDevice::flingStep()
{
    if (!pointerOverXwayland()) {
        cancelFling();
        return;
    }
    const auto time = now();
    const qreal elapsed = std::chrono::duration<qreal>(time - m_flingLastStep).count();
    m_flingLastStep = time;
    const qreal decay = std::exp(-elapsed / FlingTimeConstant);
    const QPointF distance = m_flingVelocity * FlingTimeConstant * (1 - decay) * m_scrollGain;
    m_flingVelocity *= decay;
    if (distance.y() != 0) {
        Q_EMIT pointerAxisChanged(PointerAxis::Vertical, distance.y(), 0, PointerAxisSource::Continuous, m_naturalScroll, false, time, this);
    }
    if (distance.x() != 0) {
        Q_EMIT pointerAxisChanged(PointerAxis::Horizontal, distance.x(), 0, PointerAxisSource::Continuous, m_naturalScroll, false, time, this);
    }
    Q_EMIT InputDevice::pointerFrame(this);
    if (std::hypot(m_flingVelocity.x(), m_flingVelocity.y()) < FlingStopSpeed) {
        cancelFling();
    } else {
        m_flingTimer.start();
    }
}

void AnlandInputDevice::cancelFling()
{
    m_flinging = false;
    m_flingTimer.stop();
    m_flingVelocity = QPointF();
}

void AnlandInputDevice::pointerPinch(quint32 phase, qreal scale)
{
    cancelFling();
    const auto time = eventTime();
    switch (phase) {
    case PINCH_BEGIN:
        if (m_pinching) {
            Q_EMIT pinchGestureCancelled(time, this);
        }
        m_pinching = true;
        Q_EMIT pinchGestureBegin(2, time, this);
        Q_EMIT pinchGestureUpdate(scale, 0, QPointF(), time, this);
        break;
    case PINCH_UPDATE:
        if (m_pinching) {
            Q_EMIT pinchGestureUpdate(scale, 0, QPointF(), time, this);
        }
        break;
    case PINCH_END:
        if (std::exchange(m_pinching, false)) {
            Q_EMIT pinchGestureEnd(time, this);
        }
        break;
    default:
        if (std::exchange(m_pinching, false)) {
            Q_EMIT pinchGestureCancelled(time, this);
        }
        break;
    }
}

void AnlandInputDevice::keyboardKey(quint32 keycode, bool pressed)
{
    cancelFling();
    Q_EMIT keyChanged(keycode,
                      pressed ? KeyboardKeyState::Pressed : KeyboardKeyState::Released,
                      eventTime(), this);
}

void AnlandInputDevice::touchDown(qint32 id, const QPointF &position)
{
    cancelFling();
    Q_EMIT InputDevice::touchDown(id, position, eventTime(), this);
}

void AnlandInputDevice::touchMotion(qint32 id, const QPointF &position)
{
    Q_EMIT InputDevice::touchMotion(id, position, eventTime(), this);
}

void AnlandInputDevice::touchUp(qint32 id)
{
    Q_EMIT InputDevice::touchUp(id, eventTime(), this);
}

void AnlandInputDevice::touchFrame()
{
    Q_EMIT InputDevice::touchFrame(this);
}

void AnlandInputDevice::touchCancel()
{
    Q_EMIT touchCanceled(this);
}

static constexpr quint32 BtnStylus = 0x14b;
static constexpr quint32 BtnStylus2 = 0x14c;

AnlandTabletTool::AnlandTabletTool(Type type, quint64 serial, QObject *parent)
    : InputDeviceTabletTool(parent)
    , m_type(type)
    , m_serial(serial)
{
}

quint64 AnlandTabletTool::serialId() const { return m_serial; }
quint64 AnlandTabletTool::uniqueId() const { return m_serial; }
InputDeviceTabletTool::Type AnlandTabletTool::type() const { return m_type; }
QList<InputDeviceTabletTool::Capability> AnlandTabletTool::capabilities() const
{
    return {Pressure, Tilt, Distance};
}

AnlandTabletDevice::AnlandTabletDevice(QObject *parent)
    : InputDevice(parent)
    , m_pen(InputDeviceTabletTool::Pen, 1)
    , m_eraser(InputDeviceTabletTool::Eraser, 2)
{
    m_leaveTimer.setSingleShot(true);
    m_leaveTimer.setInterval(50);
    connect(&m_leaveTimer, &QTimer::timeout, this, [this]() {
        leaveProximity(now());
    });
}

QString AnlandTabletDevice::name() const { return QStringLiteral("Portal Stylus"); }
bool AnlandTabletDevice::isEnabled() const { return m_enabled; }
void AnlandTabletDevice::setEnabled(bool enabled) { m_enabled = enabled; }
bool AnlandTabletDevice::isKeyboard() const { return false; }
bool AnlandTabletDevice::isPointer() const { return false; }
bool AnlandTabletDevice::isTouchpad() const { return false; }
bool AnlandTabletDevice::isTouch() const { return false; }
bool AnlandTabletDevice::isTabletTool() const { return true; }
bool AnlandTabletDevice::isTabletPad() const { return false; }
bool AnlandTabletDevice::isTabletModeSwitch() const { return false; }
bool AnlandTabletDevice::isLidSwitch() const { return false; }

void AnlandTabletDevice::setAxes(qreal tiltX, qreal tiltY, qreal distance)
{
    m_tiltX = tiltX;
    m_tiltY = tiltY;
    m_distance = distance;
}

AnlandTabletTool *AnlandTabletDevice::activeTool()
{
    return m_eraserActive ? &m_eraser : &m_pen;
}

void AnlandTabletDevice::toolState(const QPointF &position, qreal pressure, quint32 flags)
{
    const auto time = eventTime();
    const bool down = flags & TABLET_TOOL_TIP_DOWN;
    const bool near = down || (flags & TABLET_TOOL_IN_PROXIMITY);
    const bool eraser = flags & TABLET_TOOL_ERASER;
    const quint32 buttons = flags & (TABLET_TOOL_BUTTON1 | TABLET_TOOL_BUTTON2);

    if (!near) {
        if (m_near) {
            toolState(m_position, 0, TABLET_TOOL_IN_PROXIMITY | (m_eraserActive ? TABLET_TOOL_ERASER : 0));
            m_leaveTimer.start();
        }
        return;
    }
    m_leaveTimer.stop();
    if (m_near && eraser != m_eraserActive) {
        leaveProximity(time);
    }

    m_position = position;
    if (!down) {
        pressure = 0;
    }
    if (!m_near) {
        m_near = true;
        m_eraserActive = eraser;
        Q_EMIT tabletToolProximityEvent(position, m_tiltX, m_tiltY, 0, m_distance, true, 0, activeTool(), time, this);
    }
    if (down != m_down) {
        m_down = down;
        Q_EMIT tabletToolTipEvent(position, pressure, m_tiltX, m_tiltY, 0, m_distance, down, 0, activeTool(), time, this);
    } else {
        Q_EMIT tabletToolAxisEvent(position, pressure, m_tiltX, m_tiltY, 0, m_distance, down, 0, activeTool(), time, this);
    }

    const quint32 changed = buttons ^ m_buttons;
    m_buttons = buttons;
    if (changed & TABLET_TOOL_BUTTON1) {
        Q_EMIT tabletToolButtonEvent(BtnStylus, buttons & TABLET_TOOL_BUTTON1, activeTool(), time, this);
    }
    if (changed & TABLET_TOOL_BUTTON2) {
        Q_EMIT tabletToolButtonEvent(BtnStylus2, buttons & TABLET_TOOL_BUTTON2, activeTool(), time, this);
    }
}

void AnlandTabletDevice::leaveProximity(std::chrono::microseconds time)
{
    m_leaveTimer.stop();
    if (!m_near) {
        return;
    }
    if (m_down) {
        m_down = false;
        Q_EMIT tabletToolTipEvent(m_position, 0, m_tiltX, m_tiltY, 0, m_distance, false, 0, activeTool(), time, this);
    }
    if (m_buttons & TABLET_TOOL_BUTTON1) {
        Q_EMIT tabletToolButtonEvent(BtnStylus, false, activeTool(), time, this);
    }
    if (m_buttons & TABLET_TOOL_BUTTON2) {
        Q_EMIT tabletToolButtonEvent(BtnStylus2, false, activeTool(), time, this);
    }
    m_buttons = 0;
    m_near = false;
    endClientHover(time);
    Q_EMIT tabletToolProximityEvent(m_position, m_tiltX, m_tiltY, 0, m_distance, false, 0, activeTool(), time, this);
}

void AnlandTabletDevice::endClientHover(std::chrono::microseconds time)
{
    if (!waylandServer() || !waylandServer()->tabletManagerV2()) {
        return;
    }
    TabletSeatV2Interface *seat = waylandServer()->tabletManagerV2()->seat(waylandServer()->seat());
    TabletToolV2Interface *tool = seat ? seat->tool(activeTool()) : nullptr;
    if (!tool || !tool->currentSurface() || !tool->isClientSupported()) {
        return;
    }
    tool->sendMotion(QPointF(-1, -1));
    tool->sendFrame(std::chrono::duration_cast<std::chrono::milliseconds>(time).count());
}

void AnlandTabletDevice::cancel()
{
    leaveProximity(now());
}

AnlandInputBackend::AnlandInputBackend(AnlandBackend *backend)
    : m_backend(backend)
{
}

AnlandInputBackend::~AnlandInputBackend()
{
    QDBusConnection::sessionBus().unregisterObject(QStringLiteral("/org/kde/KWin/InputDevice"));
}

void AnlandInputBackend::initialize()
{
    QDBusConnection::sessionBus().registerObject(
        QStringLiteral("/org/kde/KWin/InputDevice"),
        QStringLiteral("org.kde.KWin.InputDeviceManager"),
        this,
        QDBusConnection::ExportAllProperties | QDBusConnection::ExportAllSignals | QDBusConnection::ExportScriptableContents);

    if (AnlandInputDevice *device = m_backend->inputDevice()) {
        Q_EMIT deviceAdded(device);
        if (device->isTouchpad()) {
            Q_EMIT deviceAdded(device->sysName());
        }
    }
    if (AnlandTabletDevice *tablet = m_backend->tabletDevice()) {
        Q_EMIT deviceAdded(tablet);
    }
}

QStringList AnlandInputBackend::devicesSysNames() const
{
    if (AnlandInputDevice *device = m_backend->inputDevice()) {
        return QStringList{device->sysName()};
    }
    return QStringList{};
}

QStringList AnlandInputBackend::ListPointers() const
{
    if (AnlandInputDevice *device = m_backend->inputDevice()) {
        if (device->isPointer()) {
            return QStringList{device->sysName()};
        }
    }
    return QStringList{};
}

QStringList AnlandInputBackend::ListKeyboards() const { return QStringList{}; }
QStringList AnlandInputBackend::ListTouch() const { return QStringList{}; }

} // namespace KWin

#include "moc_anland_input.cpp"
