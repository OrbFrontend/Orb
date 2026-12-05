# Speech-to-Text

Dictate your messages instead of typing them. Speech is transcribed on this
machine by a small Whisper model; no audio leaves Orb.

## Start dictating

1. Open the tools panel, choose **Secondary**, and find **Speech-to-Text**.
2. Select **Download speech recognizer** (about 250 MB).
3. A microphone appears beside **Send**. The first time you use it, your browser
   asks for microphone access.

On a computer, click the microphone, speak, then click it again; press Escape
instead to throw the recording away. On a phone or tablet, the microphone takes
the place of **Send**: hold it while you speak and let go when you are done.
Press Enter to send.

The words go into the message box where your cursor is, so you can fix them
before sending. Long recordings are written out in pieces as they are
transcribed; a recording stops on its own after five minutes.

**Delete speech recognizer** on the card frees the space again. Cloned voices in
[Text-to-Speech](tts.md) use the same model for their advanced mode.

## Language

Orb detects the language you speak. If short phrases come out in the wrong
language, pick yours under **Language** on the Speech-to-Text card.

## Using Orb from your phone

Browsers only allow the microphone on secure pages. When you open Orb from
another device at an `http://` address, the microphone does not appear and the
card says so. Open Orb over HTTPS, or on the same computer at `localhost`.
