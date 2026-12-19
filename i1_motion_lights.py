import os
import threading
import time
import json
from datetime import datetime
import appdaemon.plugins.hass.hassapi as hass

import light_deadline as deadline
import state_intent

DEFAULT_LAMP_TIMEOUT = 300
INTENT_HEARTBEAT_S = 3600  # H-78: republish the intent hourly

# H-85 step 2: Home Assistant forgets irisone.state_* at its own restart (the
# entity exists only because an app set it), so the deadline is also kept in a
# file. One file for every instance of this app, keyed by state_id; all
# instances share this module, so one lock serialises their read-modify-write.
DEFAULT_DEADLINE_FILE = "/conf/motion_deadlines.json"
# H-85 step 3: one deadline per light as well, under this key of the same file,
# so two apps (or two state_ids) that drive the same lamp keep each other's
# time: a lamp goes off only when every deadline on it has passed.
LIGHTS_KEY = "_lights"
_DEADLINE_FILE_LOCK = threading.Lock()


class GenericMotion(hass.Hass):
  publish_intent = False  # H-78; set from config in initialize()
  deadline_file = None  # H-85; set from config in initialize(), None = no file

  def initialize(self):
    self.log("Loading GenericMotion()")


    self.state_id = self.args.get("state_id")
    self.sensor = self.args.get("sensor", None)
    self.override_id = self.args.get("override_id")
    self.light = self.args.get("light", None)
    self.state_from = str(self.args.get("from", None))
    self.state_to = str(self.args.get("to", None))
    self.whensunup = bool(self.args.get("sunup", False))
    if self.sensor is None or self.light is None:
      self.log(" >> GenericMotion.initialize(): Warning - Not configured")
      return
    if not isinstance(self.light, list):
      self.light = [self.light]

    self.timeout = self.args.get("timeout", DEFAULT_LAMP_TIMEOUT)

    self.deadline_file = self.args.get("deadline_file", DEFAULT_DEADLINE_FILE)
    if not isinstance(self.deadline_file, str) or not self.deadline_file.strip():
      raise ValueError("deadline_file must be a non-empty path, got {!r}".format(self.deadline_file))

    # H-78: publish "off" for our lights once the shared deadline has passed,
    # for the 3-hourly expected-state check. Needs state_id: without the shared
    # deadline this app cannot tell whether a lit lamp is still its own.
    self.publish_intent = self.args.get("publish_intent", False)
    if not isinstance(self.publish_intent, bool):
      raise ValueError("publish_intent must be true or false, got {!r}".format(self.publish_intent))
    if self.publish_intent and self.state_id is None:
      raise ValueError("publish_intent needs state_id (the shared deadline)")
    self._intent_want = None
    self._intent_since = None

    # Verify the configured entities EXIST before listening to them.
    #
    # verkstad_motion has been bound to
    # binary_sensor.v0_verkstad_eye_security_motion_detection since its first
    # commit. That entity does not exist -- not under that name, not under any
    # other. The Verkstad area holds one bulb and a Z-Wave stick, and none of
    # Home Assistant's 148 motion or occupancy entities is in the workshop.
    #
    # listen_state() on a non-existent entity registers happily and never
    # fires, so the app has been loading cleanly and doing nothing at all for
    # as long as it has existed. Nothing reported it. That is the failure this
    # check removes: an app that cannot work should say so at startup.
    self._handle = None
    self._report_missing_entities()

    self.listen_state(self.motion, self.sensor)
    if self.publish_intent:
      self.run_every(self._publish_intent, "now+5", INTENT_HEARTBEAT_S)
      # Another app instance sharing this state_id (and lamp) may extend or end
      # the deadline; republish at once so no stale "off" outlives real motion.
      self.listen_state(self._deadline_changed, "irisone.state_{}".format(self.state_id))
    
    #self.listen_state(self.stored_state_update, "irisone.state_{}".format(self.state_id))
    self._resume_deadline()

    self.log(" >> GenericMotion {}:{}->{} ==> {}".format(self.sensor,
                                                         self.state_from,
                                                         self.state_to,
                                                         self.light))

  def _report_missing_entities(self):
    """Distinguish 'never existed' from 'currently down'. Returns the missing.

    A MISSING entity is a configuration error: the id is wrong or the hardware
    was removed, and no amount of waiting will fix it. An UNAVAILABLE one is a
    device that is off the network and may well come back, so it is worth a
    warning and nothing more.

    Collapsing the two would either cry wolf at every flat battery or stay
    silent about a permanently dead binding. They are different problems.
    """
    missing = []
    unavailable = []
    for entity in [self.sensor] + list(self.light):
      state = self.get_state(entity)
      if state is None:
        missing.append(entity)
      elif str(state).lower() in ("unavailable", "unknown", ""):
        unavailable.append(entity)

    if missing:
      self.log(
        " >> GenericMotion.initialize(): ENTITY DOES NOT EXIST: {}. "
        "listen_state() will register and never fire, so this app will load "
        "cleanly and do nothing. Fix the entity id or remove the app.".format(
          ", ".join(missing)
        ),
        level="ERROR",
      )
    if unavailable:
      self.log(
        " >> GenericMotion.initialize(): entity currently unavailable: {}. "
        "It may return; the app will work when it does.".format(
          ", ".join(unavailable)
        ),
        level="WARNING",
      )
    return missing

  def _set_deadline(self, off_time, cleared=None):
    """Publish the shared deadline. No timer handle is ever shared: see
    light_deadline.py for why sharing one cannot work. `cleared` names the
    lights whose own record goes with an OFF (default: all of ours)."""
    if self.state_id is None:
      return
    state = "on" if off_time else "off"
    self.set_state(
      "irisone.state_{}".format(self.state_id),
      state=state,
      attributes=deadline.as_attributes(off_time),
      replace=True,
    )
    self._store_deadline(off_time, self.light if cleared is None else cleared)

  def _get_deadline(self):
    """The shared deadline from HA; from our file when HA has no such entity
    (it lost it at an HA restart and nobody has set it since)."""
    if self.state_id is None:
      return deadline.OFF
    entity = "irisone.state_{}".format(self.state_id)
    if not self.entity_exists(entity):  # entity_exists does not log a warning
      return self._stored_deadline()
    return deadline.parse(self.get_state(entity, attribute="off_time"))

  def _read_deadline_file(self):
    try:
      with open(self.deadline_file, encoding="utf-8") as fh:
        data = json.load(fh)
      return data if isinstance(data, dict) else {}
    except FileNotFoundError:
      return {}
    except (OSError, ValueError) as exc:
      self.log(" >> GenericMotion: could not read {}: {}".format(self.deadline_file, exc),
               level="WARNING")
      return {}

  def _stored_deadline(self):
    if not self.deadline_file:
      return deadline.OFF
    with _DEADLINE_FILE_LOCK:
      return deadline.parse(self._read_deadline_file().get(str(self.state_id)))

  def _light_deadlines(self):
    """{light: its own deadline} for our lights; OFF where none is kept."""
    if not self.deadline_file:
      return {light: deadline.OFF for light in self.light}
    with _DEADLINE_FILE_LOCK:
      kept = self._read_deadline_file().get(LIGHTS_KEY)
    kept = kept if isinstance(kept, dict) else {}
    return {light: deadline.parse(kept.get(light)) for light in self.light}

  def _effective_deadlines(self, shared):
    """Per light: the later of the shared deadline and the light's own."""
    return {light: max(int(shared or deadline.OFF), own)
            for light, own in self._light_deadlines().items()}

  def _store_deadline(self, off_time, lights=()):
    """Atomic write, so a crash mid-write cannot corrupt the file. A failed
    write costs only the restart case, so it warns and carries on.
    A deadline is written onto each light only ever later (another app's
    longer time on the same lamp stands); OFF removes the named lights."""
    if not self.deadline_file:
      return
    with _DEADLINE_FILE_LOCK:
      data = self._read_deadline_file()
      before = json.dumps(data, sort_keys=True)
      key = str(self.state_id)
      kept = data.get(LIGHTS_KEY)
      kept = dict(kept) if isinstance(kept, dict) else {}
      if off_time:
        data[key] = int(off_time)
        for light in lights:
          kept[light] = max(deadline.parse(kept.get(light)), int(off_time))
      else:
        data.pop(key, None)
        for light in lights:
          kept.pop(light, None)
      if kept:
        data[LIGHTS_KEY] = kept
      else:
        data.pop(LIGHTS_KEY, None)
      if json.dumps(data, sort_keys=True) == before:
        return
      tmp = "{}.tmp".format(self.deadline_file)
      try:
        with open(tmp, "w", encoding="utf-8") as fh:
          json.dump(data, fh, sort_keys=True)
        os.replace(tmp, self.deadline_file)
      except OSError as exc:
        self.log(" >> GenericMotion: could not write {}: {}".format(self.deadline_file, exc),
                 level="WARNING")

  def _publish_intent(self, kwargs=None):
    """irisone.intent_<app>: our lights "off" once the deadline has passed,
    nothing while motion keeps them on. `since` moves only when that flips."""
    if not self.publish_intent:
      return
    now_s = int(time.time())
    eff = self._effective_deadlines(self._get_deadline())
    expect = {light: "off" for light, t in eff.items() if deadline.expired(t, now_s)}
    want = "off:" + ",".join(sorted(expect)) if expect else "none"
    now = self.get_now()
    if want != self._intent_want:
      self._intent_want, self._intent_since = want, now
    try:
      state, attrs = state_intent.build_intent(self.name, now, expect, self._intent_since)
      self.set_state(state_intent.intent_entity(self.name), state=state,
                     attributes=attrs, replace=True, check_existence=False)
    except (TypeError, AttributeError, NameError):
      raise
    except Exception as exc:
      self.log(" >> GenericMotion: could not publish the intent: {}".format(exc), level="WARNING")

  def _deadline_changed(self, entity, attribute, old, new, kwargs):
    self._publish_intent()

  def _resume_deadline(self):
    """H-85: pick up the shared deadline after an AppDaemon restart or reload.

    The deadline lives on irisone.state_<state_id> in Home Assistant and
    survives an AppDaemon restart, but the timer that acts on it does not. An
    HA restart drops the entity; then the deadline comes from our file (step 2).
    After an HA restart every light's last_changed is the restart time, so a
    deadline that passed during the restart counts as "changed after" and is
    left alone; a deadline still ahead is re-armed as usual. Without this a
    lamp lit by motion stayed on until the next motion cycle ended.
    - deadline ahead: arm our own check for when it falls due;
    - deadline passed while we were down: run the normal check soon, but only
      if one of our lights is on and none changed after the deadline (a light
      switched on after it was meant to go off is a person's, not ours).
    """
    if self.state_id is None:
      return
    now = int(time.time())
    shared = self._get_deadline()
    off_time = max([shared] + list(self._effective_deadlines(shared).values()))
    if off_time == deadline.OFF:
      return
    if shared != deadline.OFF and not self.entity_exists("irisone.state_{}".format(self.state_id)):
      # HA restarted and lost the entity: put the deadline back, so the other
      # apps on this state_id (and the H-78 intent) see it again.
      self.log("\tResume: deadline {} restored from {}".format(shared, self.deadline_file))
      self._set_deadline(shared)
    if not deadline.expired(off_time, now):
      self.log("\tResume: deadline in {}s, re-armed".format(deadline.remaining(off_time, now)))
      self._arm(deadline.remaining(off_time, now))
      return
    lit = [l for l in self.light if self.get_state(l) == "on"]
    if not lit:
      return
    touched = [l for l in lit if self._changed_at(l) > off_time]
    if touched:
      self.log("\tResume: deadline passed, but {} changed after it; left alone".format(
        ", ".join(touched)))
      return
    self.log("\tResume: deadline passed {}s ago while AppDaemon was down; checking now".format(
      now - off_time))
    self._arm(5)

  def _changed_at(self, entity_id):
    """Epoch second of the entity's last state change; 0 if unknown."""
    value = self.get_state(entity_id, attribute="last_changed")
    try:
      return int(datetime.fromisoformat(str(value)).timestamp())
    except (TypeError, ValueError):
      return 0

  def _arm(self, seconds):
    """Arm our OWN off-check. Cancelling our own previous handle is legal;
    cancelling the other app's never was -- cancel_timer is app-scoped."""
    if self._handle is not None:
      try:
        self.cancel_timer(self._handle)
      except Exception:
        pass  # a handle that has already fired is not an error
    self._handle = self.run_in(self.check_deadline, max(1, int(seconds)))

  def motion(self, entity, attribute, old, new, kwargs):
    if old == self.state_to and new != self.state_to:
      self.motion_ended()
      return
    if (old != self.state_from and "*" != self.state_from) or new != self.state_to:
      return

    if not self.whensunup and self.sun_up():
      return

    now = int(time.time())
    stored = self._get_deadline()
    off_time = deadline.extend(stored, now, self.timeout)
    self.log("\tMotion: deadline {} -> {} ({}s)".format(stored, off_time, off_time - now))

    self._set_deadline(off_time)
    for light in self.light:
      self.log("\tTurning ON '{}'".format(light))
      self.turn_on(light)
    self._arm(off_time - now)
    self._publish_intent()

  def motion_ended(self):
    """Restart the timeout from the last moment motion was seen.

    The deadline is set when motion starts, so a long motion period would
    otherwise eat into the timeout that should follow it.
    """
    now = int(time.time())
    stored = self._get_deadline()
    if deadline.expired(stored, now):
      return  # the light is not ours to keep on
    off_time = deadline.extend(stored, now, self.timeout)
    self.log("\tMotion ended: deadline {} -> {} ({}s)".format(stored, off_time, off_time - now))
    self._set_deadline(off_time)
    self._arm(off_time - now)

  def check_deadline(self, kwargs):
    """Turn off only if the shared deadline has actually passed.

    This is the whole fix. A timer that fires while the other app has since
    extended the deadline re-arms instead of killing the light, so the person
    standing in the workshop keeps their light.
    """
    self._handle = None
    now = int(time.time())
    off_time = self._get_deadline()

    if self.override_id is not None and self.get_state(self.override_id) == "off":
      # Something says keep it on a little longer; extend rather than turn off.
      off_time = deadline.extend(off_time, now, 60)
      self.log("\tOverride {} is off; extending 60s".format(self.override_id))
      self._set_deadline(off_time)
      self._arm(deadline.remaining(off_time, now))
      return

    eff = self._effective_deadlines(off_time)
    due = [light for light in self.light if deadline.expired(eff[light], now)]
    if not due:
      left = min(deadline.remaining(t, now) for t in eff.values())
      self.log("\tDeadline extended elsewhere; re-arming for {}s".format(left))
      self._arm(left)
      return

    if self.get_state(self.sensor) == self.state_to:
      # Continuous movement holds the sensor on, so no new off->on edge
      # arrives to extend the deadline. Turning off here left people moving
      # in the dark until they stood still for the sensor's cancel delay
      # (T-68: four times 10-04..10-12, sensor on for up to 365 s).
      off_time = deadline.extend(off_time, now, self.timeout)
      self.log("\tMotion still active; extending {}s".format(self.timeout))
      self._set_deadline(off_time)
      self._arm(deadline.remaining(off_time, now))
      return

    for light in due:
      self.log("\tTurning OFF {}".format(light))
      self.turn_off(light)
    pending = [light for light in self.light if light not in due]
    self._set_deadline(deadline.OFF, cleared=due)
    if pending:
      left = min(deadline.remaining(eff[light], now) for light in pending)
      self.log("\tKept on by another deadline: {}; re-arming for {}s".format(
        ", ".join(pending), left))
      self._arm(left)
    self._publish_intent()
