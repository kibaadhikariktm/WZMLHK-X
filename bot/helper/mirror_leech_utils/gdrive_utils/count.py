from logging import getLogger
from ...ext_utils.file_limit import choose_files, file_order
from ...ext_utils.file_filters import NO_ELIGIBLE
from tenacity import RetryError

from ...mirror_leech_utils.gdrive_utils.helper import GoogleDriveHelper

LOGGER = getLogger(__name__)


class GoogleDriveCount(GoogleDriveHelper):
    def __init__(self, file_filter=None, file_limit=None):
        super().__init__()
        self._file_filter = file_filter
        self._file_limit = file_limit
        self.selected_files = None

    def count(self, link, user_id):
        try:
            file_id = self.get_id_from_url(link, user_id)
        except (KeyError, IndexError):
            return (
                "Google Drive ID could not be found in the provided link",
                None,
                None,
                None,
                None,
            )
        self.service = self.authorize()
        LOGGER.info(f"File ID: {file_id}")
        try:
            return self._proceed_count(file_id)
        except Exception as err:
            if isinstance(err, RetryError):
                LOGGER.info(f"Total Attempts: {err.last_attempt.attempt_number}")
                err = err.last_attempt.exception()
            err = str(err).replace(">", "").replace("<", "")
            if "File not found" in err:
                if not self.alt_auth and self.use_sa:
                    self.alt_auth = True
                    self.use_sa = False
                    LOGGER.error("File not found. Trying with token.pickle...")
                    return self.count(link, user_id)
                msg = "File not found."
            else:
                msg = f"Error.\n{err}"
        return msg, None, None, None, None

    def _proceed_count(self, file_id):
        meta = self.get_file_metadata(file_id)
        name = meta["name"]
        LOGGER.info(f"Counting: {name}")
        mime_type = meta.get("mimeType")
        if self._file_limit is not None:
            return self._count_range(meta)
        if mime_type == self.G_DRIVE_DIR_MIME_TYPE:
            self._gdrive_directory(meta)
            mime_type = "Folder"
        else:
            if mime_type is None:
                mime_type = "File"
            if not self._file_filter or not self._file_filter.match(name):
                self.total_files += 1
                self._gdrive_file(meta)
        return name, mime_type, self.proc_bytes, self.total_files, self.total_folders

    def _gdrive_file(self, filee):
        size = int(filee.get("size", 0))
        self.proc_bytes += size

    def _gdrive_directory(self, drive_folder, prefix=""):
        files = self.get_files_by_folder_id(drive_folder["id"])
        if len(files) == 0:
            return
        for filee in files:
            display_name = filee["name"]
            shortcut_details = filee.get("shortcutDetails")
            if shortcut_details is not None:
                mime_type = shortcut_details["targetMimeType"]
                file_id = shortcut_details["targetId"]
                filee = self.get_file_metadata(file_id)
            else:
                mime_type = filee.get("mimeType")
            if mime_type == self.G_DRIVE_DIR_MIME_TYPE:
                self.total_folders += 1
                self._gdrive_directory(filee, f"{prefix}/{display_name}".lstrip("/"))
            elif not self._file_filter or not self._file_filter.match(f"{prefix}/{display_name}".lstrip("/")):
                self.total_files += 1
                self._gdrive_file(filee)

    def _count_range(self, meta):
        root_is_folder = meta.get("mimeType") == self.G_DRIVE_DIR_MIME_TYPE
        if root_is_folder:
            rows = self._iter_range_folder(meta["id"], (), set())
        elif self._file_filter and self._file_filter.match(meta["name"]):
            raise ValueError(NO_ELIGIBLE)
        else:
            rows = iter(((meta["id"], (), meta["name"], meta.get("mimeType"), int(meta.get("size", 0))),))
        selected = choose_files(rows, self._file_limit)
        paths = set()
        for _, dirs, name, _, _ in selected:
            path = tuple(part.replace("/", "") for part in (*dirs, name))
            if any(part in ("", ".", "..") or "\x00" in part for part in path):
                raise ValueError("Unsafe Google Drive name in the requested file range.")
            if path in paths:
                raise ValueError("Multiple selected Drive files have the same local path. Select a smaller range.")
            paths.add(path)
        # Refuse file/directory collisions before downloading any file.
        if any(path[:i] in paths for path in paths for i in range(1, len(path))):
            raise ValueError("Selected Drive paths conflict with a folder.")
        self.selected_files = selected
        self.proc_bytes = sum(row[4] for row in selected)
        self.total_files = len(selected)
        return (meta["name"], "Folder" if root_is_folder else (meta.get("mimeType") or "File"),
                self.proc_bytes, self.total_files, self.total_folders)

    def _iter_range_folder(self, folder_id, dirs, ancestors):
        if folder_id in ancestors:
            raise ValueError("Google Drive folder shortcut cycle detected.")
        ancestors.add(folder_id)
        try:
            rows = sorted(self.get_files_by_folder_id(folder_id),
                          key=lambda row: (*file_order(row["name"]), row["id"]))
            for item in rows:
                name = item["name"]
                shortcut = item.get("shortcutDetails") or {}
                file_id = shortcut.get("targetId", item["id"])
                mime = shortcut.get("targetMimeType", item.get("mimeType"))
                if mime == self.G_DRIVE_DIR_MIME_TYPE:
                    yield from self._iter_range_folder(file_id, (*dirs, name), ancestors)
                elif not self._file_filter or not self._file_filter.match("/".join((*dirs, name))):
                    size = (self.get_file_metadata(file_id) if shortcut else item).get("size", 0)
                    yield file_id, dirs, name, mime, int(size)
        finally:
            ancestors.remove(folder_id)
