"""A destination's files, whatever reaches them: rclone, or Proton's own CLI
for Proton Drive (#299). The path says which (proton_drive.PREFIX). Every
error is a StorageError.

wait, where there is one, is for Proton Drive, which runs one command at a
time: how long to wait for the one before. Without it, as long as a run does;
a page gives PAGE_WAIT."""
from destinations import proton_drive, rclone_util
from destinations.errors import StorageError
from destinations.proton_cli import PAGE_WAIT, RUN_WAIT

__all__ = ["PAGE_WAIT", "RUN_WAIT", "StorageError", "about", "copyto", "delete_file", "delete_files", "lsf"]


def copyto(source, target, wait=RUN_WAIT):
    """Copies one file, to a destination or from it."""
    if proton_drive.is_path(target):
        return proton_drive.upload(source, target, wait)
    if proton_drive.is_path(source):
        return proton_drive.download(source, target, wait)
    return rclone_util.copyto(source, target)


def lsf(remote_dir, wait=RUN_WAIT):
    """The names in one folder; none when it isn't there."""
    if proton_drive.is_path(remote_dir):
        return proton_drive.names(remote_dir, wait)
    return rclone_util.lsf(remote_dir)


def delete_file(path, wait=RUN_WAIT):
    if not proton_drive.is_path(path):
        return rclone_util.delete_file(path)
    for _path, error in proton_drive.delete([path], wait):
        if error:
            raise error


def delete_files(paths, missing_ok=False, wait=RUN_WAIT):
    """Deletes several, giving (path, None or the StorageError) for each in
    turn. missing_ok: one that's already gone is fine. On Proton Drive all
    are deleted together: each command there takes seconds."""
    if paths and proton_drive.is_path(paths[0]):
        yield from proton_drive.delete(paths, wait, missing_ok)
        return
    for path in paths:
        try:
            (rclone_util.delete_if_there if missing_ok else rclone_util.delete_file)(path)
        except rclone_util.RcloneError as exc:
            yield path, exc
        else:
            yield path, None


def about(root):
    """{"total", "free"} in bytes, each None when it isn't known. Proton's
    CLI can't say."""
    if proton_drive.is_path(root):
        return {"total": None, "free": None}
    return rclone_util.about(root)
