#!/bin/sh
# loadcap shim for @NAME@ (`loadcap shims`; to undo: loadcap shims remove @NAME@)
# Runs the @NAME@ that comes after this folder in PATH: through `loadcap run` when this call is a heavy one, else directly.
# Whatever goes wrong here, the real program runs. No child process before a call may be heavy: scripts call tools a thousand times.
# (The names begin with _lc_ because a variable that is in the environment already would reach the program with our value.)

# the real program, and PATH without the shims (.loadcap-shims marks every folder of shims, also a linked one or another home's)
_lc_real= _lc_path= _lc_rest=$PATH:
while [ -n "$_lc_rest" ]; do
  _lc_dir=${_lc_rest%%:*} _lc_rest=${_lc_rest#*:}
  [ -e "${_lc_dir:-.}/.loadcap-shims" ] && continue
  _lc_path=$_lc_path:$_lc_dir
  [ -z "$_lc_real" ] && [ -f "${_lc_dir:-.}/@NAME@" ] && [ -x "${_lc_dir:-.}/@NAME@" ] && _lc_real=${_lc_dir:-.}/@NAME@
done
_lc_path=${_lc_path#:}
if [ -z "$_lc_real" ]; then
  echo "@NAME@: command not found (only loadcap's shim for it: loadcap shims remove @NAME@)" >&2
  exit 127
fi

# Another tool's shim behind this one may look for the program in PATH and find this one again (pyenv, for "system").
# LOADCAP_SHIM: the last shim's process, its name, and how many are around this one. Then go on without the shims in PATH.
_lc_n=${LOADCAP_SHIM##* }
case $_lc_n in '' | *[!0-9]* | ???*) _lc_n=0 ;; esac
case $_lc_n-${LOADCAP_SHIM-} in
  2?-* | [3-9]?-*) echo "@NAME@: loadcap's shim is called by what it calls ($_lc_real)" >&2; exit 126 ;;
  [5-9]-* | ??-* | ?-"$$ @NAME@ "*) PATH=$_lc_path ;;
esac
export LOADCAP_SHIM="$$ @NAME@ $((_lc_n + 1))"

# Inside a job the outer command holds the cores already, and waits for this one: never queue here. (LOADCAP_RUN begins with the
# process of the `loadcap run` around it. When that is gone, this may be a tmux server that the job left: `loadcap run` finds out.)
if [ -n "${LOADCAP_JOB_ID-}" ] && [ -n "${LOADCAP_RUN-}" ] && kill -0 "${LOADCAP_RUN%%:*}" 2>/dev/null; then
  PATH=$_lc_path
  exec "$_lc_real" "$@"
fi
case ${LOADCAP_SHIMS-} in 0 | off | no | false) exec "$_lc_real" "$@" ;; esac
# the Tab key: argcomplete calls `pytest` for the possible words, and reads them from an open file
[ -n "${_ARGCOMPLETE-}" ] && exec "$_lc_real" "$@"

_lc_maybe=@ALWAYS@
for _lc_a do
  case $_lc_a in
    --) break ;;
    @NEVER@) exec "$_lc_real" "$@" ;;
    @WORDS@) _lc_maybe=1 ;;
  esac
done
# The project may list this call in .loadcap.json, with a slot for example. shim.py reads that properly: here only lines count that may
# name the call (a backslash can hide any letter), and a file of very many lines is left to it too. By `..`, since PWD may go through a
# link; a folder above that can't be entered ends the search.
if [ -z "$_lc_maybe" ]; then
  _lc_dir=. _lc_n=0
  until [ "$_lc_dir" -ef "${HOME:-/}" ]; do
    if [ -f "$_lc_dir/.loadcap.json" ]; then
      while read -r _lc_a || [ -n "$_lc_a" ]; do
        case $_lc_a in *\\* | *'@NAME@"'* | *'@NAME@ '*"${1-}"*) _lc_maybe=1; break ;; esac
        _lc_n=$((_lc_n + 1))
        [ $_lc_n -gt 5000 ] && _lc_maybe=1 && break
      done 2>/dev/null <"$_lc_dir/.loadcap.json"
      break
    fi
    [ -e "$_lc_dir/.git" ] || [ "$_lc_dir" -ef / ] || [ ! -d "$_lc_dir" ] && break
    _lc_dir=$_lc_dir/..
  done
fi
[ -z "$_lc_maybe" ] && exec "$_lc_real" "$@"
# `ffmpeg -i <(ffmpeg ...)`: the first would hold its cores and wait for the second one to read, which would wait for cores.
# (`ffmpeg ... | ffmpeg ...` is the same: shim.py looks at stdin, so it gets this one)
case " $*" in */dev/fd/* | */proc/self/fd/*) exec "$_lc_real" "$@" ;; esac
# part of a parallel make, which shares out its own places
case ${MAKEFLAGS-}${CARGO_MAKEFLAGS-} in *jobserver*) exec "$_lc_real" "$@" ;; esac

# What to put in front, one word per line, or nothing. Only a person at a terminal is told about the queue: for a program that reads
# stderr together with stdout, such lines would be part of what the tool says.
_lc_quiet=-q _lc_tty=
[ -t 2 ] && _lc_quiet=
[ -t 0 ] && _lc_tty=-t
_lc_front=$(@PYTHON@ -S -E @SCRIPT@ $_lc_quiet $_lc_tty @NAME@ "$@" 2>/dev/null) || _lc_front=
[ -z "$_lc_front" ] && exec "$_lc_real" "$@"
PATH=$_lc_path
set -f
IFS='
'
set -- $_lc_front "$_lc_real" "$@"
unset IFS
exec "$@"
