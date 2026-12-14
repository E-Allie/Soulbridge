"""Exercise unmodified pinned consumer functions in a disposable directory."""

import configparser
import os
import sys
from pathlib import Path

sys.path[:0] = [os.environ["SOULARR"], os.environ["SLSKD_API"]]
import soularr as sa
from slskd_api import SlskdClient

album = dict(id=1, artist=dict(artistName="A"), title="Example")


class Lidarr:
    def __init__(self):
        self.commands = []

    def get_album(self, idx):
        return album

    def post_command(self, **kw):
        self.commands.append(kw)
        return {"id": 3}

    def get_command(self, idx):
        return {
            "status": "completed",
            "commandName": "DownloadedAlbumsScan",
            "message": "Success",
            "body": self.commands[0],
        }


sa.slskd = SlskdClient(sys.argv[1], api_key=sys.argv[2])
sa.lidarr = Lidarr()
sa.config = configparser.ConfigParser()
sa.config["Search Settings"] = {"search_timeout": "250"}
sa.slskd_download_dir = sa.lidarr_download_dir = str(Path.cwd())
sa.delete_searches = True
sa.allowed_filetypes = ["wav 16/16"]
sa.minimum_match_ratio = 0.8
sa.rename_download_folders = False
sa.lidarr_disable_sync = False
sa.ignored_users = []
sa.download_filtering = False
assert sa.search_for_album(album)
found, tracks = sa.try_enqueue([dict(title="Demo", albumId=1)], sa.search_cache[1], "wav 16/16")
assert found and len(tracks) == 1
assert sa.slskd_download_status(tracks)
assert sa.downloads_all_done(tracks)[0]
assert Path(sa.downloaded_file_path(tracks[0])).is_file()
sa.process_completed_album(dict(album_id=1, files=tracks, title="Example", artist="A"), [])
assert sa.lidarr.commands == [dict(name="DownloadedAlbumsScan", path=str(Path.cwd() / "Example"))]
sa.slskd.transfers.remove_completed_downloads()
assert sa.slskd.transfers.get_all_downloads() == []
