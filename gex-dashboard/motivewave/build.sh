#!/bin/sh
# Rebuild GexLevels.jar from source against your MotiveWave SDK jar and install it.
# Usage: ./build.sh /path/to/mwave_sdk.jar      (get it from https://motivewave.com/sdk.htm)
set -e
SDK="$1"
[ -f "$SDK" ] || { echo "Pass the path to mwave_sdk.jar"; exit 1; }
cd "$(dirname "$0")"
rm -rf build && mkdir build
javac --release 11 -cp "$SDK" -d build src/com/gexbot/study/GexLevels.java
jar cf GexLevels.jar -C build com
mkdir -p "$HOME/MotiveWave Extensions"
cp GexLevels.jar "$HOME/MotiveWave Extensions/"
touch "$HOME/MotiveWave Extensions/.last_updated"
echo "Installed to ~/MotiveWave Extensions/GexLevels.jar"
