from collections.abc import Callable
from openpilot.common.time_helpers import system_time_valid
from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigButton, BigToggle, BigMultiToggle, BigMultiParamToggle, BigParamControl, \
  BigCircleParamControl, GreyBigButton
from openpilot.selfdrive.ui.mici.widgets.dialog import BigDialog, BigInputDialog, BigConfirmationCircleButton
from openpilot.system.ui.lib.application import gui_app
from openpilot.selfdrive.ui.layouts.settings.common import (LANE_CENTER_OFFSET_LABELS, LANE_CENTER_OFFSET_VALUES,
                                                            LANE_CENTERING_E2E_AUTHORITY_LABELS, LANE_CENTERING_E2E_AUTHORITY_VALUES,
                                                            closest_value_index, restart_needed_callback)
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.widgets.ssh_key import SshKeyFetcher

ONROAD_STYLE_LABELS = ("normal", "gta", "top view")  # OnroadStyle param: 0, 1, 2
CAM_FOLLOW_LABELS = ("off", "blinker", "steering", "both")  # BlindspotCamFollow param: 0, 1, 2, 3


class AlphaLongConfirmPage(NavScroller):
  def __init__(self, on_confirm: Callable[[], None]):
    super().__init__()

    accept = BigConfirmationCircleButton("enable alpha\nlongitudinal",
                                         gui_app.texture("icons_mici/setup/driver_monitoring/dm_check.png", 64, 64),
                                         lambda: self.dismiss(on_confirm))

    self._scroller.add_widgets([
      GreyBigButton("enabling alpha longitudinal", "scroll to continue",
                    gui_app.texture("icons_mici/setup/warning.png", 64, 64)),
      GreyBigButton("", "WARNING: alpha longitudinal control may disable Automatic Emergency Braking (AEB)"),
      GreyBigButton("", "On this car, openpilot defaults to the stock system's built-in ACC."),
      GreyBigButton("", "Enabling this will switch to openpilot longitudinal control."),
      accept,
    ])


class DeveloperLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()
    self._ssh_fetcher = SshKeyFetcher(ui_state.params)

    def github_username_callback(username: str):
      if username:
        self._ssh_keys_btn.set_value("loading...")
        self._ssh_keys_btn.set_enabled(False)

        def on_response(error):
          self._ssh_keys_btn.set_enabled(True)
          if error is None:
            self._ssh_keys_btn.set_value(username)
          else:
            self._ssh_keys_btn.set_value("not set")
            gui_app.push_widget(BigDialog("", error))

        self._ssh_fetcher.fetch(username, on_response)
      else:
        self._ssh_fetcher.clear()
        self._ssh_keys_btn.set_value("not set")

    def ssh_keys_callback():
      github_username = ui_state.params.get("GithubUsername") or ""
      dlg = BigInputDialog("enter GitHub username...", github_username, minimum_length=0, confirm_callback=github_username_callback)
      if not system_time_valid():
        dlg = BigDialog("", "Please connect to Wi-Fi to fetch your key.")
        gui_app.push_widget(dlg)
        return
      gui_app.push_widget(dlg)

    txt_ssh = gui_app.texture("icons_mici/settings/developer/ssh.png", 56, 64)
    github_username = ui_state.params.get("GithubUsername") or ""
    self._ssh_keys_btn = BigButton("ssh keys", "not set" if not github_username else github_username, icon=txt_ssh,
                                   description="Grant SSH access to all public keys in your GitHub settings. Only enter your own username.")
    self._ssh_keys_btn.set_click_callback(ssh_keys_callback)

    # adb, ssh, ssh keys, debug mode, joystick debug mode, longitudinal maneuver mode, ip address
    # ******** Main Scroller ********
    self._adb_toggle = BigCircleParamControl(gui_app.texture("icons_mici/adb_short.png", 82, 82), "AdbEnabled", icon_offset=(0, 12),
                                             description="Use Android Debug Bridge (ADB) over USB or the network.", title="enable ADB")
    self._ssh_toggle = BigCircleParamControl(gui_app.texture("icons_mici/ssh_short.png", 82, 82), "SshEnabled", icon_offset=(0, 12),
                                             description="Access the device remotely using your SSH keys.", title="enable SSH")
    self._joystick_toggle = BigToggle("joystick debug\nmode", initial_state=ui_state.params.get_bool("JoystickDebugMode"),
                                      toggle_callback=self._on_joystick_debug_mode, description="Control the car with a joystick for debugging.")
    self._long_maneuver_toggle = BigToggle("longitudinal maneuver mode", initial_state=ui_state.params.get_bool("LongitudinalManeuverMode"),
                                           toggle_callback=self._on_long_maneuver_mode,
                                           description="Run longitudinal maneuvers for testing gas and brake control.")
    self._lat_maneuver_toggle = BigToggle("lateral maneuver mode", initial_state=ui_state.params.get_bool("LateralManeuverMode"),
                                          toggle_callback=self._on_lat_maneuver_mode,
                                          description="Run lateral maneuvers for testing steering control.")
    self._alpha_long_toggle = BigToggle("alpha longitudinal", initial_state=ui_state.params.get_bool("AlphaLongitudinalEnabled"),
                                        toggle_callback=self._on_alpha_long_enabled,
                                        description="Use alpha openpilot longitudinal control instead of stock ACC. This may disable Automatic Emergency " +
                                                    "Braking (AEB).")
    self._navigation_toggle = BigParamControl("navigation (alpha)", "NavigationEnabled",
                                              description="Turn-by-turn navigation with a route map. Set a destination from comma connect.")
    self._debug_mode_toggle = BigParamControl("ui debug mode", "ShowDebugInfo",
                                              toggle_callback=lambda checked: (gui_app.set_show_touches(checked), gui_app.set_show_fps(checked)),
                                              description="Show touch locations and the UI frame rate.")
    self._planted_steering_toggle = BigParamControl("planted steering", "PlantedSteering",
                                                    description="Firmer, less floaty steering: stronger curve feedforward, " +
                                                                "tighter lane hold, and damping against weave. Applies " +
                                                                "within about a second.")
    self._drive_narration_toggle = BigParamControl("drive narration", "DriveNarration",
                                                   description="Short captions on the driving screen when openpilot reacts to " +
                                                               "the lead car: slowing or stopping for it, a car cutting in, " +
                                                               "or a car drifting in to merge. Needs openpilot longitudinal.")
    self._narration_voice_toggle = BigParamControl("narration voice", "DriveNarrationVoice",
                                                   description="Speak the drive narration out loud, through a USB speaker " +
                                                               "when one is plugged in. Voice, volume and greeting are in sunnylink.")
    self._greet_name_toggle = BigParamControl("greet by name", "DriveNarrationGreetName",
                                              description="Say your name before the onroad greeting and show it on screen. " +
                                                          "Pick it in sunnylink, or type it below. Names without a recorded voice clip are only shown.")

    def name_callback(name: str):
      name = name.strip()[:24]
      ui_state.params.put("DriveNarrationName", name)
      self._name_btn.set_value(name or "Not set")

    def name_click():
      gui_app.push_widget(BigInputDialog("enter your name...", ui_state.params.get("DriveNarrationName") or "",
                                         minimum_length=0, confirm_callback=name_callback))

    self._name_btn = BigButton("your name", ui_state.params.get("DriveNarrationName") or "Not set",
                               description="The name the narration greets you by, when none is picked in sunnylink.")
    self._name_btn.set_click_callback(name_click)

    def token_text(token: str) -> str:
      return f"set (...{token[-4:]})" if token else "Not set"

    def token_callback(token: str):
      token = token.strip()[:64]
      ui_state.params.put("Narration511Token", token)
      self._token_btn.set_value(token_text(token))

    def token_click():
      gui_app.push_widget(BigInputDialog("511 token...", ui_state.params.get("Narration511Token") or "",
                                         minimum_length=0, confirm_callback=token_callback))

    self._token_btn = BigButton("511 token", token_text(ui_state.params.get("Narration511Token") or ""),
                                description="Free 511 SF Bay open data token (from 511.org/open-data) for live road info: " +
                                            "incidents on the road ahead and express lane tolls. Needs internet while driving.")
    self._token_btn.set_click_callback(token_click)
    self._usb_audio_toggle = BigParamControl("usb speaker", "UsbAudioOutput",
                                             description="Play all sounds through a USB speaker when one is plugged in. " +
                                                         "Urgent alarms also stay on the built-in speaker (sunnylink setting).")
    self._onroad_style_toggle = BigMultiParamToggle("onroad view", "OnroadStyle", list(ONROAD_STYLE_LABELS),
                                                    description="normal: stock sunnypilot onroad screen, none of our changes (narrator voice still on).\n" +
                                                                "gta: GTA VI-style color grade with your car, the lead and a blue path.\n" +
                                                                "top view: bird's-eye 3D scene built from what the camera sees.")
    self._stop_line_assist_toggle = BigParamControl("stop-line assist", "StopLineAssist",
                                                    description="Experimental Mode: stop a few metres earlier for red lights " +
                                                                "and stop lines, braking firmer if needed. Only adds braking.")
    self._stop_sign_toggle = BigParamControl("california stop", "CaliforniaStop",
                                             description="On: the model's rolling stop at stop signs. Off (default): a full stop " +
                                                         "a few metres before the line when the car's camera recognises the sign.")
    self._potholes_toggle = BigParamControl("pothole map", "RecordPotholes",
                                            description="Note each sharp jolt the comma feels while driving " +
                                                        "(potholes, bad patches, bumps) with where it happened. " +
                                                        "Kept on the comma; spots felt on several drives are the real ones.")
    self._share_potholes_toggle = BigParamControl("share potholes", "SharePotholes",
                                                  description="Swap rough spots felt on 3+ drives with other commas " +
                                                              "through the shared pothole-map Google Drive folder. " +
                                                              "Never within half a mile of where you park. Needs rclone.")
    self._cam_follow_toggle = BigMultiParamToggle("camera follows", "BlindspotCamFollow", list(CAM_FOLLOW_LABELS),
                                                  description="The OBSBOT turns on its own.\n" +
                                                              "blinker: 60 degrees toward the side you signal.\n" +
                                                              "steering: with the steering wheel, like headlights " +
                                                              "that follow the steering.\n" +
                                                              "both: the blinker while it's on, else the steering.")
    self._small_toggle = BigParamControl("google drive", "BlindspotSmall",
                                         description="Uploads 5-minute low-res dashcam videos to Google Drive " +
                                                     "(Comma-Dashcam/Front, Left, Right), plus the comma's road " +
                                                     "video with a telemetry overlay (speed, steering, gas, brake, " +
                                                     "alerts) in qcamera, while the comma has internet, a phone " +
                                                     "hotspot too. HD stays on the card. Needs rclone.")
    self._mic_toggle = BigParamControl("dashcam mic", "BlindspotMic",
                                       description="Records the cabin's sound from a separate USB mic on the hub " +
                                                   "onto the front camera's videos (HD, low-res and the Google " +
                                                   "Drive uploads). A camera's own mic is never used. In " +
                                                   "California, tell passengers: recording a conversation " +
                                                   "needs everyone's consent.")
    self._lane_centering_toggle = BigParamControl("SPLC (StarPilot Lane Centering)", "LaneCentering",
                                                  toggle_callback=self._update_lane_centering_settings_enabled,
                                                  description="Experimentally bias the model command toward the detected lane center. Requires two " +
                                                              "confident lane lines and remains subject to normal curvature and jerk limits. Not " +
                                                              "available while Blendful is enabled.")
    self._lane_centering_pause_toggle = BigToggle("SPLC pause on signal",
                                                  initial_state=bool(ui_state.params.get("LaneCenteringPauseOnSignal", return_default=True)),
                                                  toggle_callback=self._on_lane_centering_pause_on_signal,
                                                  description="Fade the lane-centering correction out when a turn signal is active so it does not " +
                                                              "fight a lane change or turn.")
    # explicit font sizes: at the defaults these labels wrap enough to hide the selected-value line
    self._lane_center_offset_toggle = BigMultiToggle("SPLC center offset", list(LANE_CENTER_OFFSET_LABELS),
                                                     select_callback=self._on_lane_center_offset, font_size=40,
                                                     description="Shift the lane-centering target left or right of the lane center. The controller " +
                                                                 "automatically reduces the offset when the detected lane is narrow.")
    self._lane_centering_e2e_authority_toggle = BigMultiToggle("SPLC e2e override", list(LANE_CENTERING_E2E_AUTHORITY_LABELS),
                                                               select_callback=self._on_lane_centering_e2e_authority, font_size=40,
                                                               description="How strongly a confident end-to-end model path can override lane " +
                                                                           "centering when it deliberately departs the lane center. 100% gives the " +
                                                                           "model full authority; 0% disables break-in.")

    self._scroller.add_widgets([
      self._adb_toggle,
      self._ssh_toggle,
      self._ssh_keys_btn,
      self._joystick_toggle,
      self._long_maneuver_toggle,
      self._lat_maneuver_toggle,
      self._alpha_long_toggle,
      self._debug_mode_toggle,
      self._navigation_toggle,
      self._onroad_style_toggle,
      self._planted_steering_toggle,
      self._drive_narration_toggle,
      self._narration_voice_toggle,
      self._greet_name_toggle,
      self._name_btn,
      self._token_btn,
      self._usb_audio_toggle,
      self._stop_line_assist_toggle,
      self._stop_sign_toggle,
      self._potholes_toggle,
      self._share_potholes_toggle,
      self._small_toggle,
      self._mic_toggle,
      self._cam_follow_toggle,
      self._lane_centering_toggle,
      self._lane_centering_pause_toggle,
      self._lane_center_offset_toggle,
      self._lane_centering_e2e_authority_toggle,
    ])

    # Toggle lists
    self._refresh_toggles = (
      ("AdbEnabled", self._adb_toggle),
      ("SshEnabled", self._ssh_toggle),
      ("JoystickDebugMode", self._joystick_toggle),
      ("LongitudinalManeuverMode", self._long_maneuver_toggle),
      ("LateralManeuverMode", self._lat_maneuver_toggle),
      ("AlphaLongitudinalEnabled", self._alpha_long_toggle),
      ("ShowDebugInfo", self._debug_mode_toggle),
      ("NavigationEnabled", self._navigation_toggle),
      ("LaneCentering", self._lane_centering_toggle),
      ("PlantedSteering", self._planted_steering_toggle),
      ("DriveNarration", self._drive_narration_toggle),
      ("DriveNarrationVoice", self._narration_voice_toggle),
      ("DriveNarrationGreetName", self._greet_name_toggle),
      ("UsbAudioOutput", self._usb_audio_toggle),
      ("StopLineAssist", self._stop_line_assist_toggle),
      ("CaliforniaStop", self._stop_sign_toggle),
      ("RecordPotholes", self._potholes_toggle),
      ("SharePotholes", self._share_potholes_toggle),
      ("BlindspotSmall", self._small_toggle),
      ("BlindspotMic", self._mic_toggle),
    )
    onroad_blocked_toggles = (self._adb_toggle, self._joystick_toggle)
    release_blocked_toggles = (self._joystick_toggle, self._long_maneuver_toggle, self._lat_maneuver_toggle, self._alpha_long_toggle, self._navigation_toggle)
    engaged_blocked_toggles = (self._long_maneuver_toggle, self._lat_maneuver_toggle, self._alpha_long_toggle)

    # Hide non-release toggles on release builds
    for item in release_blocked_toggles:
      item.set_visible(not ui_state.is_release)

    # Disable toggles that require offroad
    for item in onroad_blocked_toggles:
      item.set_enabled(lambda: ui_state.is_offroad())

    # Disable toggles that require not engaged
    for item in engaged_blocked_toggles:
      item.set_enabled(lambda: not ui_state.engaged)

    # Set initial state
    if ui_state.params.get_bool("ShowDebugInfo"):
      gui_app.set_show_touches(True)
      gui_app.set_show_fps(True)

    ui_state.add_offroad_transition_callback(self._update_toggles)

  def _update_state(self):
    super()._update_state()
    self._ssh_fetcher.update()

  def show_event(self):
    super().show_event()
    self._update_toggles()

  def _update_toggles(self):
    ui_state.update_params()

    # CP gating
    if ui_state.CP is not None:
      alpha_avail = ui_state.CP.alphaLongitudinalAvailable
      if not alpha_avail or ui_state.is_release:
        self._alpha_long_toggle.set_visible(False)
        ui_state.params.remove("AlphaLongitudinalEnabled")
      else:
        self._alpha_long_toggle.set_visible(True)

      long_man_enabled = ui_state.has_longitudinal_control and ui_state.is_offroad()
      self._long_maneuver_toggle.set_enabled(long_man_enabled)
      self._lat_maneuver_toggle.set_enabled(ui_state.is_offroad())
    else:
      self._long_maneuver_toggle.set_enabled(False)
      self._lat_maneuver_toggle.set_enabled(False)
      self._alpha_long_toggle.set_visible(False)

    # Refresh toggles from params to mirror external changes
    style = int(ui_state.params.get("OnroadStyle", return_default=True) or 0)
    if 0 <= style < len(ONROAD_STYLE_LABELS):
      self._onroad_style_toggle.set_value(ONROAD_STYLE_LABELS[style])
    follow = int(ui_state.params.get("BlindspotCamFollow", return_default=True) or 0)
    if 0 <= follow < len(CAM_FOLLOW_LABELS):
      self._cam_follow_toggle.set_value(CAM_FOLLOW_LABELS[follow])
    for key, item in self._refresh_toggles:
      item.set_checked(ui_state.params.get_bool(key))
    # like sunnypilot's notes beside a toggle: what the Google Drive upload still needs, else "ready"
    from openpilot.selfdrive.blindspot import small
    needed = small.setup_needed(ui_state.params.get_bool("BlindspotCam"))
    self._small_toggle.set_value(needed or "ready")

    # SPLC and Blendful both steer toward lane center; Blendful wins and SPLC is forced off while it is on
    blendful_on = ui_state.params.get_bool("Blendful")
    if blendful_on and ui_state.params.get_bool("LaneCentering"):
      ui_state.params.put_bool("LaneCentering", False, block=True)
      self._lane_centering_toggle.set_checked(False)
    self._lane_centering_toggle.set_enabled(not blendful_on)
    lane_centering_value = "blendful is on" if blendful_on else ""
    if self._lane_centering_toggle.value != lane_centering_value:
      self._lane_centering_toggle.set_value(lane_centering_value)

    # this param defaults to enabled, so read it with its declared default
    self._lane_centering_pause_toggle.set_checked(bool(ui_state.params.get("LaneCenteringPauseOnSignal", return_default=True)))
    self._lane_center_offset_toggle.set_value(
      LANE_CENTER_OFFSET_LABELS[closest_value_index(LANE_CENTER_OFFSET_VALUES, ui_state.params.get("LaneCenterOffset", return_default=True))])
    self._lane_centering_e2e_authority_toggle.set_value(
      LANE_CENTERING_E2E_AUTHORITY_LABELS[
        closest_value_index(LANE_CENTERING_E2E_AUTHORITY_VALUES, ui_state.params.get("LaneCenteringE2EAuthority", return_default=True))])
    self._update_lane_centering_settings_enabled(ui_state.params.get_bool("LaneCentering"))

  def _update_lane_centering_settings_enabled(self, enabled: bool):
    self._lane_centering_pause_toggle.set_enabled(enabled)
    self._lane_center_offset_toggle.set_enabled(enabled)
    self._lane_centering_e2e_authority_toggle.set_enabled(enabled)

  def _on_lane_centering_pause_on_signal(self, state: bool):
    ui_state.params.put_bool("LaneCenteringPauseOnSignal", state, block=True)

  def _on_lane_center_offset(self, value: str):
    ui_state.params.put("LaneCenterOffset", LANE_CENTER_OFFSET_VALUES[LANE_CENTER_OFFSET_LABELS.index(value)], block=True)

  def _on_lane_centering_e2e_authority(self, value: str):
    ui_state.params.put("LaneCenteringE2EAuthority", LANE_CENTERING_E2E_AUTHORITY_VALUES[LANE_CENTERING_E2E_AUTHORITY_LABELS.index(value)], block=True)

  def _on_joystick_debug_mode(self, state: bool):
    ui_state.params.put_bool("JoystickDebugMode", state, block=True)
    ui_state.params.put_bool("LongitudinalManeuverMode", False, block=True)
    self._long_maneuver_toggle.set_checked(False)
    ui_state.params.put_bool("LateralManeuverMode", False, block=True)
    self._lat_maneuver_toggle.set_checked(False)

  def _on_long_maneuver_mode(self, state: bool):
    ui_state.params.put_bool("LongitudinalManeuverMode", state, block=True)
    ui_state.params.put_bool("JoystickDebugMode", False, block=True)
    self._joystick_toggle.set_checked(False)
    ui_state.params.put_bool("LateralManeuverMode", False, block=True)
    self._lat_maneuver_toggle.set_checked(False)
    restart_needed_callback()

  def _on_lat_maneuver_mode(self, state: bool):
    ui_state.params.put_bool("LateralManeuverMode", state, block=True)
    ui_state.params.put_bool("ExperimentalMode", False, block=True)
    ui_state.params.put_bool("JoystickDebugMode", False, block=True)
    self._joystick_toggle.set_checked(False)
    ui_state.params.put_bool("LongitudinalManeuverMode", False, block=True)
    self._long_maneuver_toggle.set_checked(False)
    restart_needed_callback()

  def _on_alpha_long_enabled(self, state: bool):
    def do_toggle(_state: bool):
      ui_state.params.put_bool("AlphaLongitudinalEnabled", _state, block=True)
      restart_needed_callback()
      self._update_toggles()

    if state:
      # Don't show enabled state until confirm
      self._alpha_long_toggle.set_checked(False)
      gui_app.push_widget(AlphaLongConfirmPage(lambda: do_toggle(True)))
    else:
      do_toggle(False)
