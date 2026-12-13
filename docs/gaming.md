# Gaming nodes

A node can also stream a game to a television, on the same GPU it lends to inference. This
is the practical guide. The reasoning behind the split — a switch rather than a shared
scheduler, why the render surface is a swappable decision rather than a settled one — is in
`CLAUDE.md` under *Machines: a head and its nodes*.

## What a gaming node adds

Everything a plain node already is (see `docs/nodes.md`), plus:

- **The switch** — `workbench-gaming.service`, which stops Ollama and re-registers the node
  as not offering inference the moment a game needs the card back, and reverses both when
  the game ends. Driven by Sunshine's `global_prep_cmd` — which lives in `sunshine.conf`,
  not in `apps.json`; see the troubleshooting table for what putting it in the wrong one
  costs.
- **A render surface** — Steam and Sunshine need something to capture from, and a node has
  no monitor. `x11-dummy` is the default: a virtual X11 display plus NvFBC capture, chosen
  for being the deeper community precedent specifically for Sunshine on NVIDIA, not because
  it is the newer or lighter option. See `render.py`'s own docstring before touching this.
- **Steam and Sunshine themselves**, and Steam actually *running*: `workbench-steam.service`,
  a unit of the gaming user's own, starts it in Big Picture at boot. Nothing used to — a
  gaming node installed Steam and never once ran it.
- **An audio server.** A node has no sound card, so PipeWire starts with no sink and
  Sunshine — which captures a sink's *monitor* — has nothing to record. The installer adds
  PipeWire and a null sink named `workbench-stream` for games to play into.

## Installing one

```sh
sudo ./install.sh --role=node --capabilities=inference,gaming --gaming-user=<the person>
```

`--gaming-user` is not optional in practice: it is whose graphical session Sunshine and
Steam run in, whose groups get Sunshine's capture permissions, and the one account the
polkit rule names. Defaults to `$SUDO_USER`, which is right whenever the person running the
installer is the person who will play — wrong, and silently so, in a container or
already-root shell, which is why it is required rather than guessed there.

Re-running the same command is safe. It is also how you turn a plain node into a gaming
one after the fact, or pick up a changed template.

## The render surface, and what running it found

- **`workbench-x11.service` is a system unit, root, and that is load-bearing rather than a
  narrow-privilege afterthought.** A first attempt ran the X server as a `systemd --user`
  unit for the gaming account, on the theory that Steam and Sunshine's own privilege
  narrowing should extend to the display too. It cannot work, independent of any one
  machine's configuration: a user unit always runs as whoever's own systemd instance loaded
  it, so it can never be root — and opening the VT this needs is root-only on a machine with
  no setuid `Xorg.wrap` (confirmed on this project's own node: `/dev/tty7` is `crw-------`,
  zero permission bits for anyone else, `tty`-group membership included). Steam and Sunshine
  are unaffected — they are X *clients*, connecting to `:0`, and stay on the gaming account.
- **The Xorg `ConnectedMonitor` / `CustomEDID` trick has run against real hardware and
  worked** on the first try, once the unit itself was fixed. `python -m workbench.doctor`'s
  render-surface check is a real probe now, not a permanent `unknown`.
- **A cheap HDMI dummy plug (~$5-10) is still worth knowing about** as a fallback, per an
  explicit decision to try the software-only virtual display first — it gives a real EDID
  instead of a synthetic one, if a different card ever needs it.
- **`gamescope`** is named in `config.RENDER_BACKENDS` and stubbed in `render.py`, but not
  implemented — NVIDIA's headless-Wayland output story has historically been the
  less-exercised path on that vendor's driver, which is why `x11-dummy` was tried first, not
  a reason to expect `gamescope` to fail if it is ever built.

## The GPU has to be new enough, and nothing says so when it isn't

Sunshine's bundled ffmpeg is built against a specific NVENC API version, and the driver
has to meet it. On this project's node it did not — Sunshine wanted API 13.1 and the
driver offered 13.0:

```
Error: [h264_nvenc] Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0
Error: [h264_nvenc] The minimum required Nvidia driver for nvenc is 610.00 or newer
Info: Encoder [nvenc] failed
Info: Found H.264 encoder: libx264 [software]
```

**The stream still worked.** Smooth, right resolution, correct colour — encoded by the CPU
on a machine bought for its graphics card. Sunshine prints those errors under its own
`// Ignore any errors mentioned above, they are not relevant. //` banner, because the
fallback is genuinely the right behaviour on a node with no GPU. Nothing was red, and
`nvidia-smi` is perfectly happy either way: it reports the driver, never whether Sunshine
can use it.

`python -m workbench.doctor` now asks the only question that separates the two cases —
which encoder was actually chosen — and warns when the answer is `[software]`. The fix is a
driver series, and it needs a reboot, so it is reported with its command rather than done
for you, exactly as the GPU driver itself is.

## Pairing

Sunshine's pairing is a one-time browser action, the same shape as joining a tailnet or
signing the agent in — not something `install.sh` can do for you. Visit
`https://<the node>:47990` and pair whatever will stream from it (a Moonlight client, for
instance). `python -m workbench.doctor` reports whether this has happened, reading
Sunshine's own `sunshine_state.json` — the paired clients are `root.named_devices`, each
under the name that was typed into Moonlight.

## Signing in to Steam

The other one-time step, and the same shape as pairing: it needs your Steam account, which
no script can know. It does not need a keyboard. Open a stream — Steam is already on
screen in Big Picture — choose to sign in with a QR code, and scan it with the Steam app's
Steam Guard tab. The doctor reports whether this has happened, and as whom.

Two things Steam does on a node that it would never do on a desk, both handled by the unit
rather than by you:

- **Its first launch asks a question on screen.** Ubuntu's `steam` wrapper shows an
  "Install / Cancel" dialog acknowledging that Steam is proprietary, before Steam exists
  at all, and has no flag to skip it. On a machine nobody can click on, Steam simply never
  ran. The unit puts a small stand-in `zenity` first on its `PATH` that answers exactly that
  question, by title, and passes every other one to the real zenity.
- **Big Picture draws black without `-cef-disable-gpu`.** On a laptop with Intel graphics
  beside the NVIDIA card, Steam's embedded browser drew with the one that has no screen,
  and Big Picture was a full-screen window of solid black. The unit draws Steam's menus on
  the CPU instead; games are separate processes and still get the NVIDIA card.

A deploy keeps the unit current and enabled but never restarts Steam, because that would
end whatever game it is running.

## Playing with a laptop's keyboard and mouse

Some games want a keyboard and mouse, not a controller. From any machine that can `ssh` to
the gaming node:

```sh
.venv/bin/python -m workbench.input_share homebox-node-1
```

A window opens. Click in it and it goes fullscreen and takes the keyboard and mouse: the
laptop's screen now stands for the television's, pointer position for pointer position.
**Ctrl+Alt+Shift, held together, gives them back.** The window takes focus rather than
grabbing the keyboard, so Alt+Tab and Super still reach the laptop and are always a way out.

It sends input only — no picture and no sound. The game is on the television, so this is for
sitting in front of the television with the laptop on your knee. To play *at* the laptop,
stream to it instead: a Moonlight client there sends its own keyboard and mouse, and needs
none of this.

The input skips Moonlight and the client node entirely. One `ssh` connection carries it to
the gaming node, where a small stdlib script (`input_share/inject.py`, sent as source over
that same connection, so it needs no deploy) replays it through XTest on the display Sunshine
is already capturing. The stream to the television carries on unchanged, and the controller
still works alongside.

Whatever ends the session — the chord, closing the window, the laptop sleeping, the network
dropping — releases every key and button on the node, so nothing is left held there.

## Checking it

```sh
/srv/workbench/.venv/bin/python -m workbench.doctor
```

adds six questions on top of a plain node's: is Steam installed, run and signed in, is
Sunshine installed, is a render surface actually up, will it stay up rather than blank, has
anything paired with Sunshine, and was the last stream encoded on the GPU. None of these
fail the doctor's exit code — a gaming node missing Steam
still lends its GPU to inference exactly as well as one that was never asked to game.

The pairing check reads Sunshine's own `sunshine_state.json` and reports the client by the
name you typed into Moonlight, so it says *paired with roth* rather than *1 client*.

## When something is wrong

| Symptom | Where to look |
|---|---|
| The doctor says Steam or Sunshine is missing | Re-run the install command above |
| A stream goes black about ten minutes in, and stays black | The X server blanked itself: Xorg's defaults blank after ten idle minutes and a stream sends no local input. The config now turns that off and every deploy tick applies it to the running server; by hand, `DISPLAY=:0 xset s off s noblank -dpms` on the node |
| Steam never appears on the stream, and the doctor says it has never run | `systemctl --user status workbench-steam` as the gaming user. A node installed before the unit existed needs one more `install.sh` to start it; its first launch is also where the wrapper's acceptance dialog used to stop everything |
| The television shows only a pointer on black, yet the game's music still plays | The X server was restarted under the game — `journalctl -u workbench-x11` shows when. Once, that was needrestart after a nightly unattended upgrade; the installer now writes `/etc/needrestart/conf.d/50-workbench.conf` to stop it. The game cannot reattach to a new display: `systemctl --user restart workbench-steam` as the gaming user brings Big Picture back, and the game is relaunched from there |
| Big Picture is a solid black screen | Steam started without `-cef-disable-gpu` — by hand, most likely. Stop it and `systemctl --user start workbench-steam` as the gaming user |
| A stream connects but shows nothing | `systemctl status workbench-x11` on the node — a system unit, so no `--user`/`-M` needed; no render surface means nothing to capture |
| Sunshine's prep command does not flip the switch | `systemctl status workbench-gaming` on the node (also a system unit); confirm the polkit rule was granted (`ls /etc/polkit-1/rules.d/`) |
| The switch flips but inference never comes back | `journalctl -u ollama`; `python -m workbench.gaming stop` by hand reports the same thing Sunshine's `undo` command would |
| Steam or Sunshine cannot reach the GPU | `groups <gaming user>` — should include `video`, `input` and `render`; `install_sunshine()` restarts that account's `user@<uid>.service` whenever it actually grants one, since an already-running manager does not otherwise see it |
| Sunshine reports `Permission denied` opening `/dev/dri/renderD*` | That is the `render` group, not `video` — two different groups on the same directory. Only the fallback encoders need it, so a node missing it still streams via NvFBC and looks fine |
| Sunshine reports `Permission denied` opening `/dev/dri/card*` | The group grant above did happen, but on an account whose `user@<uid>.service` was already running from an earlier `loginctl enable-linger` — its manager has to be restarted (not just the group added) before anything it starts inherits the new group |
| Sunshine's log says its own unit "could not be found" | It ships as `app-dev.lizardbyte.app.Sunshine.service`, not `sunshine.service` — `SUNSHINE_UNIT_NAME` in `install_node.py` names the real one |
| Steam's postinst asks for a 32-bit NVIDIA package interactively | `_nvidia_i386_gl_package()` derives `libnvidia-gl-<series>:i386` from the installed driver's own version; a first guess (`nvidia-driver-libs`) was never a real package at all |
| Moonlight connects but there is nothing to select, or a stream shows nothing | `apps.json` needs at least one entry — the installer writes a bare `"Desktop"` app (no `cmd`, meaning "stream whatever is already on screen") |
| The stream is silent | `pactl list short sinks` as the gaming user (with `XDG_RUNTIME_DIR=/run/user/<uid>`) — there should be a `workbench-stream` sink. Sunshine makes its own `sink-sunshine-stereo` per stream and restores the previous default afterwards, so there has to be one to restore to |
| Streaming works but the node never gives its GPU back | You disconnected rather than quitting. Sunshine keeps an app session open across a client disconnect on purpose — a Wi-Fi hiccup should not kill your game — and only runs the `undo` command when the *app* is quit. Quit from Moonlight (or `moonlight-qt quit <node>`), or `systemctl stop workbench-gaming` on the node. A reboot also clears it, since the unit is deliberately never enabled |
| Sunshine is `enabled` but not running after a reboot | Its packaged unit is `WantedBy=graphical-session.target`, a target a headless node never reaches. The installer writes a drop-in and `add-wants default.target` instead — a node installed before that existed needs one more `install.sh` |
| Sunshine can't find the display at all | Nothing sets `DISPLAY` for a `systemd --user` manager on its own; `render.py` writes `~/.config/environment.d/10-workbench-display.conf` for the gaming user and restarts their manager so it takes effect immediately, not just after a reboot |
