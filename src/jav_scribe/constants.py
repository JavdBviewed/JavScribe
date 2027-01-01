APP_NAME = "JavScribe"
from . import __version__ as APP_VERSION  # 单一真源：包 __init__.__version__（与 pyproject 版本同步）

AUDIO_EXTS = ["mp3", "wav", "flac", "m4a", "aac", "ogg", "wma", "opus", "mka"]
VIDEO_EXTS = ["mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "ts", "m2ts", "mpg", "mpeg"]
ALL_EXTS = AUDIO_EXTS + VIDEO_EXTS
ALL_EXTS_SET = {f".{e}" for e in ALL_EXTS}

DEFAULT_LANG_TAG = "zh"

CONFIG_FILE = "config.json"
CONFIG_DIR_NAME = ".jav_scribe"

DEFAULT_PROGRESS_HOST = "127.0.0.1"
DEFAULT_PROGRESS_PORT = 8300
