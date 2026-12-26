# Xiaoyu Live — User Guide

Xiaoyu Live (羽瞳) is an experimental macOS app. You talk to your Mac, and Xiaoyu looks at the screen and
does the thing for you: clicks, types, switches apps, or just answers a question about what is on screen.

This guide covers the standalone installer. It is an early release — read "Known limitations" before you
rely on it.

## Requirements

- A Mac with Apple silicon, macOS 14 or later. Intel Macs are not supported.
- Your own OpenAI API key, with access to the four models listed under "Models used" below. OpenAI
  bills your account for the usage; Xiaoyu Live adds no charge and cannot tell you the cost.
- A network connection that can reach the OpenAI API. The app has no proxy setting of its own.

## Install

1. Download the installer from the [Xiaoyu Live 0.2.1 release](https://github.com/pholex/zhinu/releases/tag/live-v0.2.1). Xiaoyu Live releases are the ones
   tagged `live-v…` on the [Releases](https://github.com/pholex/zhinu/releases) page; the `v…` releases
   are the Xiaoyu command-line tool.
2. Open `Xiaoyu-Live-<version>-arm64.dmg` and drag **Xiaoyu Live** to Applications.
3. Open it. A feather icon appears in the menu bar; there is no Dock icon.
4. On first launch it asks for your OpenAI API key. The key is saved on this Mac only, in Xiaoyu's user
   configuration (`~/.config/xiaoyu/.env`, readable only by you). If you already use the `xiaoyu`
   command-line tool with a key configured, you are not asked.

You do not need Python, the Xiaoyu command-line tool, or anything else: the app carries its own runtime.

## Permissions

macOS asks for these the first time each one is needed:

| Permission | Asked for | Why |
|---|---|---|
| Microphone | Xiaoyu Live | To hear you. |
| Speech Recognition | Xiaoyu Live | Only used when realtime voice is turned off. |
| Accessibility | Xiaoyu Computer Use | To read the interface and to click and type. |
| Screen Recording | Xiaoyu Computer Use | To take the screenshots the model looks at. |

**Xiaoyu Computer Use** is a small helper app that Xiaoyu Live installs for you
(`~/Library/Application Support/xiaoyu/computer-use/`). It is shared with the Xiaoyu command-line tool, so
you grant these two permissions once.

## Using it

- Press **⌥Space** (Option-Space) to start a conversation. Wait for the greeting, then just talk. You can
  interrupt her at any time. Press ⌥Space again to end.
- Ask for something on screen: "make this paragraph bold", "open the settings for this document",
  "what does this error say?".
- While she is working you can cut in with a correction ("no, the other one"), by voice or by typing in
  the card.
- Press **Esc twice** to stop a task.

Some short phrases are handled on your Mac without a round trip to the model:

| Say | What happens |
|---|---|
| "stop", "cancel", "never mind" | The current task stops. |
| "press enter", "undo", "select all", "left left down" | Those keys are pressed right away. |
| "turn off monitoring" / "turn on monitoring" | She stops / resumes looking at the screen. |
| "yes", "go ahead" / "no", "cancel" | Answers a confirmation card. |

### Confirmation cards

Opening, viewing and searching are done without asking. Before an action that is hard to undo — sending,
deleting, paying, signing in or out — she shows a card and waits. Answer by voice or by clicking.
If you already said what you wanted ("send it"), she does not ask again. Your answers are remembered per
app and kind of action; **Forget remembered approvals and refusals** in the menu clears them.

She never types into password fields, and she does not look at or operate Keychain Access or Passwords:
when one of them comes to the front, monitoring turns off by itself.

### The menu

The feather icon in the menu bar has the switches: speak replies aloud, watch the screen, really act
(turn it off to rehearse without touching anything), the optional second-model review, the API key,
open at login, and the language.

## Language

The interface follows your Mac's preferred language: Chinese on a Chinese system, English otherwise.
To pick one yourself, choose **语言 / Language** in the menu; the app reopens in that language.

She answers in the language you speak to her. The instructions given to the models are written in
Chinese in both cases; only what you see and hear changes. Diagnostic logs are in Chinese.

The wake animation follows the app language. In English, Xiaoyu looks up and says **“Xiaoyu here.”**
In Chinese, she says **“小羽在呢。”** You can mute the greeting with **Greet me when voice connects**.

The English animations say **Screen access allowed** when you enable monitoring and **Monitoring off**
when you disable it. A blue feather means Xiaoyu has permission. The gold ring lights up only while
she requests a screen image or samples a window to check for changes.

## Models used

With the default settings Xiaoyu Live calls four OpenAI models, all with your API key:

| Model | What it does | When it is called |
|---|---|---|
| `gpt-realtime-2.1` | The voice conversation: hears you and speaks back. | Continuously while a conversation is open. |
| `gpt-4o-mini-transcribe` | Turns what you said into text. | Inside the voice conversation, as you speak. |
| `gpt-6.3-astra` | Looks at the screen and decides what to click and type. | When you ask her to do something or ask about the screen. |
| `gpt-4o-mini-tts` | Synthesises fallback greetings when needed. | The included English recording needs no request. Other greetings are cached on first use. |

## What leaves your Mac

Everything below goes to OpenAI, using your API key. Nothing is sent to the makers of Xiaoyu Live; the
app has no analytics and no account.

- **Your voice.** While a conversation is open, microphone audio streams continuously to the realtime
  voice model (`gpt-realtime-2.1`). Her voice comes back from it.
- **Screenshots of the whole screen and a list of windows.** One full-screen screenshot at the start of
  each task, after each app switch, and after you cut in, sent to the model that looks at the screen
  (`gpt-6.3-astra`). Every visible window is in the picture, not only the app you asked about. Password
  managers and system authentication dialogs are removed from the picture and the list.
- **A screenshot and the accessibility text of the app being operated**, to the same model.
- **Your pointer position**, while she is looking at the screen.
- **What you said, as text.** The transcript (made by `gpt-4o-mini-transcribe` within the voice
  conversation) is passed to the model that looks at the screen.
- **The name of the frontmost app**, when monitoring is off — the name only, no screenshot.
- **Fallback greeting lines**, if needed, to OpenAI's speech synthesis (`gpt-4o-mini-tts`), to prepare the
  greeting audio. These are fixed sentences; nothing of yours is in them.
- **With the optional second review turned on:** the app name, window title and the name of the element
  about to be clicked go to the reviewing model.

Anything visible in a window can be seen by the model. Do not use it on a window that shows secrets or
verification codes. Turn off **Watch the screen** (or say "turn off monitoring") whenever you do not
want the screen looked at.

Stored on your Mac: the API key, your remembered approvals, words you corrected after a mishearing,
procedures you taught her, and logs under `~/Library/Logs/` (`XiaoyuLive.log`,
`XiaoyuLive-backend.log`). Logs record the number of characters typed, not the text.

## Known limitations

- Experimental. It has been exercised on a small number of apps; expect mistakes, and watch what it does.
- The confirmation rules match button names against a word list. In some phrasings a payment or other
  risky step may not be recognised, and a negative request ("don't delete it") can be read as consent.
  The optional second-model review catches more of these; it is off by default.
- Audio has been verified on the built-in MacBook microphone and one Bluetooth headset. Other headsets,
  USB microphones and audio interfaces are untested. Bluetooth headsets switch to call quality while a
  conversation is open; that is a Bluetooth limitation.
- No automatic updates. Download a newer installer to update.
- English support is new: the interface text and local voice phrases are tested offline, but
  conversations in English have had little real-world use.

## Troubleshooting

- **She does not respond to your voice.** Open `~/Library/Logs/XiaoyuLive.log` and find the last line
  containing `送出` — it gives the number of audio chunks sent and the peak level. Zero chunks means no
  sound was captured; check the input device in System Settings → Sound.
- **"Backend: not connected".** Choose **Restart backend** from the menu. If it keeps failing, see
  `~/Library/Logs/XiaoyuLive-backend.log`.
- **Nothing happens when she should click.** Check that Xiaoyu Computer Use is enabled under
  System Settings → Privacy & Security → Accessibility and Screen Recording.
- **⌥Space is taken by another app.** Run
  `defaults write app.xiaoyu.live shortcut ctrl+shift+space` in Terminal and reopen the app.

## Uninstall

Quit the app, delete **Xiaoyu Live** from Applications, and remove:

- `~/Library/Application Support/xiaoyu/live/`
- `~/Library/Application Support/xiaoyu/computer-use/` (only if you do not use the Xiaoyu command-line tool)
- `~/Library/Logs/XiaoyuLive*.log`
- `~/Library/Preferences/app.xiaoyu.live.plist`
- your API key in `~/.config/xiaoyu/.env`, if nothing else uses it
