# Light Designer: multi-device plan (Hue + Twinkly)

Status: Hue effects, effect descriptions, speed number, light filter and Twinkly support are done and confirmed on the real string
(find, brightness, colour, built-in + uploaded effects, save/load). Added after that (tested against fake devices only, NOT yet on real hardware):
Twinkly Effect/Colour mode, Setup window with status dots, Hue scenes per room.

## Architecture (as built)
- `twinkly.py` (no Qt): discovery, `Twinkly` client (login renewed automatically on 401), effect list with fingerprints, `match_effect`,
  `apply_command`, `restore_state`, `run_step`, `TwinklyLive` (background sender for the live preview).
- Script step: `{"label", "method": "TWINKLY", "url": "twinkly://<device id>", "body": <command>, "designer": {"light": "tw:<id>", "body", "fx"}}`.
  Command = `{"mode": "off"}` | `{"mode": "color", "brightness": 1-100, "color": [r,g,b]}` | `{"mode": "effect", "brightness", "effect": <fingerprint>}`.
  `lights.run_script` hands these steps to `twinkly.run_step`; Hue steps are unchanged. Old scripts run and round-trip unchanged.
- Config: `lights_config["twinkly"] = {"devices": {id: {"ip","name"}}, "names": {builtin unique_id: user name}}`. No token is stored.
  Built-in effect names are designer-side only (config + the name inside the script's effect fingerprint); nothing is written to the lights.
- Designer UI: main window has a device row (green dot = connected, grey = saved but not connected) and a "⚙ Setup" button.
  Setup is a non-modal dialog holding the Hue bridge and Twinkly connection widgets; it opens by itself on first start.
  Twinkly: after Find (or saved lights reconnect) the IP field + Connect are greyed (still usable); after a typed IP connects, Find is greyed. Typing in the IP field un-greys.
  List grouped by room ("Tavern"), "Other lights", "✨ Twinkly"; a Twinkly string is one light with id `tw:<device id>`.
- Twinkly editor modes: Off | White | Color | ✨ Effect. The effect list is only shown in Effect mode (no "None" entry). White/Color replace the effect
  (remembered as `last_fx`, so Effect comes back with it); Off keeps it. Hue lights are unchanged (effect list with "None" entry).

## Hue scenes per room
- `HueClient.scenes_report()` (v2 `/room` + `/scene`): scenes of rooms only (zone scenes skipped), `group` = room number via `id_v1`, `dynamic` = scene has a colour/ct palette.
  Fetched at connect and on Refresh; failure just means an empty list.
- Designer: selecting a room (or lights of one room) shows a "Hue scene" box: dropdown + "Animated" tick (only for scenes with a palette).
  Live recall through `LiveSender` with `uuid=("scene", id)`: `PUT {HUE2}/scene/<id>` body `{"recall":{"action":"active","duration":<fade ms>}}` or `{"recall":{"action":"dynamic_palette"}}`.
  The chosen scene is marked in the room row ("🎬 Ember (animated)"). Scene recall marks the room's lights for "Restore original lights".
- Script step: `{"label", "method":"PUT", "url":"{HUE2}/scene/<uuid>", "headers":{"hue-application-key":"{HUEKEY}"}, "body": recall, "designer":{"scene":{room, room_name, name, dynamic}}}`.
  Saved BEFORE the single-light steps (scene sets the base, lights fine-tune); steps of a loaded script keep their order. `run_script` paces scene steps like light steps.
- Loading: scene found by id, else by room name + scene name (ids change after a bridge reset); not found -> the step is kept unchanged and a message says so.
- Not verified on a real bridge: v2 scene recall (`active` + `duration`, `dynamic_palette`), and whether a normal light command stops a running dynamic scene (Restore relies on it).

## Finding effects again
- Each effect has the lights' own `unique_id`. Scripts store a fingerprint: kind, unique_id, name, frames, fps. The position number is never used.
- Matching order: 1) same unique_id, 2) same name + same frames/fps (e.g. re-uploaded), 3) same name if only one has it, else not found.
- Built-in effects (5, no names in the API) match by unique_id only; the user can name them (stored in `twinkly.names`).
- Not found: running a script stops with a clear message; loading it in the designer leaves the effect out and says so; Refresh drops it and says so.

## Twinkly findings on the user's real string (Twinkly Strings, 600 LED RGB, TWS600STP, fw 2.9.1, family M)
- Discovery, login, reads worked. `POST /led/color` takes `{red,green,blue}` or `{hue,saturation,value}` after `POST /led/mode {"mode":"color"}`.
- Brightness `POST /led/out/brightness {"mode":"enabled","type":"A","value":0-100}`; mode `off` = off.
- 5 built-in effects (ids only), `POST /led/mode {"mode":"effect","effect_id":n}` where n = position in `unique_ids`; `GET /led/effects/current` returns `preset_id`.
- Uploaded effects ("movies"): `GET /movies` (id, name, unique_id, frames_number, fps, plus available_frames, max_capacity, max 55). Ids are positions and can shift.
  `POST /movies/current {"id"}` then `POST /led/mode {"mode":"movie"}` works (confirmed through the designer).
- One login at a time: a new login invalidates the old token ("Invalid Token", HTTP 401). Fix: renew login and repeat once (in probe and twinkly.py).
- Effects have no colour/speed parameters. Not used: playlist, timer, music, `/led/movie/config` (frame_delay might give a speed control; untested).

## Tools
- `tools/twinkly_probe.py`: finds lights, reads capabilities, optional `--write-test`, `--restore-from <report>`.
- Tests (fake Hue incl. rooms/scenes, fake Twinkly): test_lights_fx, test_designer_fx, test_designer_new, test_menu, test_twinkly, test_designer_tw (73), test_designer_scenes (33).

## Open / next
1. User tries on real hardware: Twinkly Effect/Colour switch, Setup window, scene recall (static, animated), save + run a script with a scene.
2. Possible: after a scene recall, read the room's lights back so the swatches show the scene's colours (today: "Capture current look").
3. Optional: frame_delay as a speed control for Twinkly effects; later devices (same pattern: client module, step type, light entry).
