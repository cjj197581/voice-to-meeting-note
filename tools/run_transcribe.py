"""Wrapper: discover MP3 and run transcribe, avoiding bash Chinese path issues."""
import sys, os
from pathlib import Path

# The directory containing MP3 files (passed as arg, ASCII-safe)
mp3_dir = Path(sys.argv[1])
mp3_files = [f for f in mp3_dir.glob("*.mp3")]
if not mp3_files:
    print(f"No MP3 files in {mp3_dir}")
    sys.exit(1)

# Filter out any temp copies like meeting.mp3
originals = [f for f in mp3_files if f.stem != "meeting"]
mp3_path = originals[0] if originals else mp3_files[0]
print(f"Found: {mp3_path.name}")

# Set sys.argv as transcribe.py expects, then run its main
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.argv = ["transcribe.py", str(mp3_path)]
import transcribe
transcribe.main()
