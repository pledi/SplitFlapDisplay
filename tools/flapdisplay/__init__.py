"""Display controller: drives the split-flap modules over RS-485 and runs
apps (clock, messages, ...) on them. Needs only Flask and pyserial, so it
runs on a Raspberry Pi; flapcal (camera calibration, Mac) builds on it."""
