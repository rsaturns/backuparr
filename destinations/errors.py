"""The error every way of reaching a destination raises: rclone's
(rclone_util.RcloneError) and Proton's CLI's (proton_cli.ProtonDriveError).
Code that uses a destination catches this one (destinations/storage.py)."""


class StorageError(RuntimeError):
    """str() can be the full failed command; .detail is just the cause (and a
    hint), which is what a log line or the UI needs."""

    def __init__(self, message, detail=None):
        super().__init__(message)
        self.detail = detail or message
