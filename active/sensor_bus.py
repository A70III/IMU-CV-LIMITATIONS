"""
Fan-out bus for the ORPHE sensor callbacks.

`orphe_core.Orphe` keeps exactly one callback per data type (`got_acc_callback`
and friends), so anything that wants to consume a stream - the dashboard
`Store`, the session recorder, a future logger - has to go through one
dispatcher instead of overwriting each other's attributes.

Channels per unit address:

    acc    AccData,       normalised int16 / 32768
    cacc   AccData,       converted to g
    gyro   GyroData,      normalised int16 / 32768
    cgyro  GyroData,      converted to deg/s
    quat   QuatData,      normalised int16 / 32768
    packet bytes,         the whole BLE notification (v3 = 4 samples inside)

Subscriptions are keyed by address, not by `Orphe` instance, so they survive a
reconnect: the unit comes back, `Hub.attach()` re-registers the same `fan()`
closures, and the recorder keeps appending to the file it already opened.
"""

import sys
import traceback

KINDS = ("acc", "cacc", "gyro", "cgyro", "quat", "packet")

# address -> {kind: [callable, ...]}
SENSORS = {}

_warned = set()


def channels(address):
    """Per-address dispatch table, created on first use."""
    table = SENSORS.get(address)
    if table is None:
        table = SENSORS[address] = {kind: [] for kind in KINDS}
    return table


def subscribe(address, kind, fn):
    """Add a sink. Ignores duplicates so re-attaching cannot double-write."""
    sinks = channels(address)[kind]
    if fn not in sinks:
        sinks.append(fn)
    return fn


def unsubscribe(address, kind, fn):
    sinks = channels(address)[kind]
    if fn in sinks:
        sinks.remove(fn)


def dispatch(address, kind, value):
    """Call every sink. One failing sink must never break the others."""
    table = SENSORS.get(address)
    if not table:
        return
    for fn in tuple(table[kind]):
        try:
            fn(value)
        except Exception as exc:  # a broken sink is a bug, not a reason to drop data
            key = (address, kind, id(fn))
            if key not in _warned:
                _warned.add(key)
                print(f"! sensor sink failed on {kind} for {address}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                traceback.print_exc(limit=3)


def fan(address, kind):
    """Callback to hand to `orphe.set_got_*_callback()`."""
    def _call(value):
        dispatch(address, kind, value)
    return _call


def install_raw_packet_hook(orphe, address):
    """Wrap the notification handler so raw payloads reach the `packet` sinks.

    Done here (instead of patching `legacy/orphe_core.py`) because
    `start_sensor_values_notification()` looks the bound method up on the
    instance, so replacing it before the stream starts is enough - and the
    legacy parser stays untouched.

    The replacement must be a coroutine function: bleak decides whether to hand
    the handler to `asyncio.create_task` with `inspect.iscoroutinefunction`
    (bleak/__init__.py), and a plain function would be called synchronously with
    its coroutine dropped - the units would stream and nothing would ever parse.
    """
    original = getattr(orphe, "sensor_values_notification_handler", None)
    if original is None or getattr(original, "__self__", None) is not orphe:
        return  # already wrapped, or this Orphe has a different shape
    if getattr(original, "_sensor_bus_wrapped", False):
        return

    async def handler(sender, data):
        dispatch(address, "packet", data)
        return await original(sender, data)

    handler._sensor_bus_wrapped = True
    orphe.sensor_values_notification_handler = handler
