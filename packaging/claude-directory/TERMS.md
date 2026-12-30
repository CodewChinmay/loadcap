# Terms of use

These terms are for the loadcap plugin in this folder and for the command-line tool `loadcap` that it needs. Both are free,
open-source software under the [Apache License 2.0](https://github.com/Ibrahem-al/loadcap/blob/main/LICENSE). By installing or
using them you accept that license. This page says what it means here. Where the two differ, the license counts.

## What loadcap does on your computer

- It decides when a command that goes through it starts. A command can wait, for minutes or longer.
- It can pause, slow down or end commands that go through it: when you or a program running as you asks for it, when a limit
  that you set is passed, or when memory runs short.
- It starts nothing at login unless you run `loadcap init`.

So save your work, and keep a backup of what you can't lose. Don't use loadcap for anything where a command that waits, stops or
fails could hurt somebody or cause great damage, such as medical devices, vehicles or production systems.

## No warranty

The software comes "as is", without a warranty of any kind. You decide whether it is right for you, and you use it at your own
risk (section 7 of the license).

## Limited liability

As far as the law allows, the author and the contributors aren't liable for damages from using loadcap or from not being able to
use it. That includes lost data or work, work that stands still, and a computer that fails (section 8 of the license).

## Your agent

The plugin gives Claude instructions. Claude decides for itself what it runs, and can make mistakes. What it may do on your
computer is up to you: look at the commands it asks about, and at your permission settings.

## Who is behind it

loadcap is made by the loadcap authors, not by Anthropic. Anthropic doesn't sponsor or endorse it, and gives no support for it.
Please bring questions, problems and claims about loadcap to the project, not to Anthropic:
[issues](https://github.com/Ibrahem-al/loadcap/issues), or for a security problem a
[private report](https://github.com/Ibrahem-al/loadcap/security/advisories/new).

If you don't accept this, don't install it. To remove it: `loadcap uninstall --purge`, then uninstall the tool and the plugin.
