#!/bin/bash
# RJBench container entry point.
#
#   selftest                 play a short run twice on fresh servers and check they agree
#   tas <args...>            the toolkit command line (harness/tas.py)
#   video <args...>          render a run (harness/video.py)
#   anything else            run it as a command (default: bash)
set -e
cd "$RJB_HOME"

case "$1" in
  selftest) shift; exec python docker/selftest.py "$@" ;;
  tas)      shift; exec python harness/tas.py "$@" ;;
  video)    shift; exec python harness/video.py "$@" ;;
  *)        exec "$@" ;;
esac
