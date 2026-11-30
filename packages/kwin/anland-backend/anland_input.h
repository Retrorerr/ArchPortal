/*
    KWin - the KDE window manager
    This file is part of the KDE project.

    SPDX-License-Identifier: GPL-2.0-or-later
*/
#pragma once

#include "core/inputbackend.h"
#include "core/inputdevice.h"

#include <KConfigGroup>
#include <QTimer>

#include <chrono>
#include <deque>
#include <optional>

namespace KWin
{

class AnlandBackend;

void setAnlandEventTime(std::optional<std::chrono::nanoseconds> time);

class AnlandInputDevice : public InputDevice
{
    Q_OBJECT
    Q_CLASSINFO("D-Bus Interface", "org.kde.KWin.InputDevice")
    Q_PROPERTY(bool touchpad READ isTouchpad CONSTANT)
    Q_PROPERTY(bool pointer READ isPointer CONSTANT)
    Q_PROPERTY(QString name READ name CONSTANT)
    Q_PROPERTY(QString sysName READ sysName CONSTANT)
    Q_PROPERTY(bool supportsDisableEvents READ falseValue CONSTANT)
    Q_PROPERTY(bool enabled READ trueValue CONSTANT)
    Q_PROPERTY(int supportedButtons READ zeroValue CONSTANT)
    Q_PROPERTY(bool supportsLeftHanded READ falseValue CONSTANT)
    Q_PROPERTY(bool leftHandedEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool leftHanded READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsPointerAcceleration READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsPointerAccelerationProfileFlat READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsPointerAccelerationProfileAdaptive READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsDisableWhileTyping READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsDisableEventsOnExternalMouse READ falseValue CONSTANT)
    Q_PROPERTY(qreal defaultPointerAcceleration READ zeroRealValue CONSTANT)
    Q_PROPERTY(bool defaultPointerAccelerationProfileFlat READ falseValue CONSTANT)
    Q_PROPERTY(bool defaultPointerAccelerationProfileAdaptive READ falseValue CONSTANT)
    Q_PROPERTY(bool disableEventsOnExternalMouseEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool disableWhileTypingEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(qreal pointerAcceleration READ zeroRealValue CONSTANT)
    Q_PROPERTY(bool pointerAccelerationProfileFlat READ falseValue CONSTANT)
    Q_PROPERTY(bool pointerAccelerationProfileAdaptive READ falseValue CONSTANT)
    Q_PROPERTY(bool disableEventsOnExternalMouse READ falseValue CONSTANT)
    Q_PROPERTY(bool disableWhileTyping READ falseValue CONSTANT)
    Q_PROPERTY(int tapFingerCount READ zeroValue CONSTANT)
    Q_PROPERTY(bool supportsMiddleEmulation READ falseValue CONSTANT)
    Q_PROPERTY(bool tapToClickEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool tapAndDragEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool tapDragLockEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool middleEmulationEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool tapToClick READ falseValue CONSTANT)
    Q_PROPERTY(bool tapAndDrag READ falseValue CONSTANT)
    Q_PROPERTY(bool tapDragLock READ falseValue CONSTANT)
    Q_PROPERTY(bool middleEmulation READ falseValue CONSTANT)
    Q_PROPERTY(bool lmrTapButtonMapEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool lmrTapButtonMap READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsNaturalScroll READ isTouchpad CONSTANT)
    Q_PROPERTY(bool naturalScrollEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool naturalScroll READ isNaturalScroll WRITE setNaturalScroll NOTIFY naturalScrollChanged)
    Q_PROPERTY(bool supportsScrollTwoFinger READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsScrollEdge READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsScrollOnButtonDown READ falseValue CONSTANT)
    Q_PROPERTY(bool scrollTwoFingerEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool scrollEdgeEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(bool scrollOnButtonDownEnabledByDefault READ falseValue CONSTANT)
    Q_PROPERTY(quint32 defaultScrollButton READ zeroUnsignedValue CONSTANT)
    Q_PROPERTY(bool scrollTwoFinger READ falseValue CONSTANT)
    Q_PROPERTY(bool scrollEdge READ falseValue CONSTANT)
    Q_PROPERTY(bool scrollOnButtonDown READ falseValue CONSTANT)
    Q_PROPERTY(quint32 scrollButton READ zeroUnsignedValue CONSTANT)
    Q_PROPERTY(qreal scrollFactor READ scrollFactor WRITE setScrollFactor NOTIFY scrollFactorChanged)
    Q_PROPERTY(bool supportsClickMethodAreas READ falseValue CONSTANT)
    Q_PROPERTY(bool supportsClickMethodClickfinger READ falseValue CONSTANT)
    Q_PROPERTY(bool defaultClickMethodAreas READ falseValue CONSTANT)
    Q_PROPERTY(bool defaultClickMethodClickfinger READ falseValue CONSTANT)
    Q_PROPERTY(bool clickMethodAreas READ falseValue CONSTANT)
    Q_PROPERTY(bool clickMethodClickfinger READ falseValue CONSTANT)

public:
    explicit AnlandInputDevice(QObject *parent = nullptr);
    ~AnlandInputDevice() override;

    QString name() const override;
    QString sysName() const;
    bool isEnabled() const override;
    void setEnabled(bool enabled) override;
    LEDs leds() const override;
    void setLeds(LEDs leds) override;

    bool isKeyboard() const override;
    bool isPointer() const override;
    bool isTouchpad() const override;
    bool isTouch() const override;
    bool isTabletTool() const override;
    bool isTabletPad() const override;
    bool isTabletModeSwitch() const override;
    bool isLidSwitch() const override;

    bool falseValue() const;
    bool trueValue() const;
    int zeroValue() const;
    quint32 zeroUnsignedValue() const;
    qreal zeroRealValue() const;
    bool isNaturalScroll() const;
    void setNaturalScroll(bool enabled);
    qreal scrollFactor() const;
    void setScrollFactor(qreal factor);

    void pointerMotionAbsolute(const QPointF &position);
    void pointerMotion(const QPointF &position, const QPointF &delta, const QPointF &deltaNonAccelerated);
    void pointerButton(quint32 button, bool pressed);
    void pointerAxis(PointerAxis axis, qreal delta, qint32 deltaV120);
    void pointerAxisFinger(PointerAxis axis, qreal delta);
    void pointerAxisStop(PointerAxis axis);
    void pointerPinch(quint32 phase, qreal scale);
    void keyboardKey(quint32 keycode, bool pressed);
    void touchDown(qint32 id, const QPointF &position);
    void touchMotion(qint32 id, const QPointF &position);
    void touchUp(qint32 id);
    void touchFrame();
    void touchCancel();
    void outputFrame();

Q_SIGNALS:
    void naturalScrollChanged();
    void scrollFactorChanged();

private:
    void startFling(PointerAxis axis, std::chrono::microseconds time);
    void flingStep();
    void cancelFling();

    struct ScrollSample
    {
        std::chrono::microseconds time;
        PointerAxis axis;
        qreal delta;
    };

    bool m_enabled = true;
    KConfigGroup m_config;
    bool m_naturalScroll = false;
    qreal m_scrollFactor = 1.0;
    qreal m_x11ScrollFactor = 1.0;
    qreal m_scrollGain = 1.0;
    QPointF m_scrollCarry;
    bool m_fingerScrolling = false;
    bool m_pinching = false;
    std::deque<ScrollSample> m_scrollSamples;
    QTimer m_flingTimer;
    bool m_flinging = false;
    QPointF m_flingVelocity;
    std::chrono::microseconds m_flingStart{0};
    std::chrono::microseconds m_flingLastStep{0};
    qreal m_flingMotion = 0;
};

class AnlandTabletTool : public InputDeviceTabletTool
{
    Q_OBJECT

public:
    AnlandTabletTool(Type type, quint64 serial, QObject *parent = nullptr);

    quint64 serialId() const override;
    quint64 uniqueId() const override;
    Type type() const override;
    QList<Capability> capabilities() const override;

private:
    Type m_type;
    quint64 m_serial;
};

class AnlandTabletDevice : public InputDevice
{
    Q_OBJECT

public:
    explicit AnlandTabletDevice(QObject *parent = nullptr);

    QString name() const override;
    bool isEnabled() const override;
    void setEnabled(bool enabled) override;

    bool isKeyboard() const override;
    bool isPointer() const override;
    bool isTouchpad() const override;
    bool isTouch() const override;
    bool isTabletTool() const override;
    bool isTabletPad() const override;
    bool isTabletModeSwitch() const override;
    bool isLidSwitch() const override;

    void setAxes(qreal tiltX, qreal tiltY, qreal distance);
    void toolState(const QPointF &position, qreal pressure, quint32 flags);
    void cancel();

private:
    AnlandTabletTool *activeTool();
    void leaveProximity(std::chrono::microseconds time);
    void endClientHover(std::chrono::microseconds time);

    AnlandTabletTool m_pen;
    AnlandTabletTool m_eraser;
    QTimer m_leaveTimer;
    bool m_enabled = true;
    bool m_near = false;
    bool m_down = false;
    bool m_eraserActive = false;
    quint32 m_buttons = 0;
    QPointF m_position;
    qreal m_tiltX = 0;
    qreal m_tiltY = 0;
    qreal m_distance = 0;
};

class AnlandInputBackend : public InputBackend
{
    Q_OBJECT
    Q_CLASSINFO("D-Bus Interface", "org.kde.KWin.InputDeviceManager")
    Q_PROPERTY(QStringList devicesSysNames READ devicesSysNames CONSTANT)

public:
    explicit AnlandInputBackend(AnlandBackend *backend);
    ~AnlandInputBackend() override;
    using InputBackend::deviceAdded;
    using InputBackend::deviceRemoved;

    void initialize() override;
    QStringList devicesSysNames() const;

    Q_SCRIPTABLE QStringList ListPointers() const;
    Q_SCRIPTABLE QStringList ListKeyboards() const;
    Q_SCRIPTABLE QStringList ListTouch() const;

Q_SIGNALS:
    void deviceAdded(const QString &sysName);
    void deviceRemoved(const QString &sysName);

private:
    AnlandBackend *m_backend;
};

} // namespace KWin
