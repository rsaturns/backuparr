"""A streamed multipart/form-data upload body."""
import io
import os
import secrets

_MIB = 1024 * 1024


class MultipartFile:
    """A multipart/form-data body holding one file, read from disk while
    it's sent: requests' files= would build the whole body in memory, and
    a backup can be gigabytes. Pass it as data= with its content_type as
    the Content-Type header, and close() it afterwards. fields: text fields
    sent before the file ({name: value}), such as Portainer's backup
    password (#283)."""

    def __init__(self, path, field, filename, content_type, fields=None):
        boundary = secrets.token_hex(16)
        self.content_type = f"multipart/form-data; boundary={boundary}"
        head = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                       for name, value in (fields or {}).items())
        head = (head + f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n").encode()
        self._ends = head, f"\r\n--{boundary}--\r\n".encode()
        self._length = sum(map(len, self._ends)) + os.path.getsize(path)
        self._file = open(path, "rb")
        self.seek(0)

    def __len__(self):
        return self._length

    def read(self, size=-1):
        out = b""
        while self._parts and (size < 0 or len(out) < size):
            chunk = self._parts[0].read(-1 if size < 0 else size - len(out))
            if chunk:
                out += chunk
            else:
                self._parts.pop(0)
        self._sent += len(out)
        return out

    # requests sends a body again when the app's URL redirects the upload (a
    # proxy's http:// to https://, say), if it's a stream (__iter__) that
    # says where it is and goes back there.
    def __iter__(self):
        return iter(lambda: self.read(_MIB), b"")

    def tell(self):
        return self._sent

    def seek(self, offset):
        """Only back to the start."""
        if offset:
            raise ValueError("an upload can only be sent again from its start")
        head, tail = self._ends
        self._file.seek(0)
        self._parts = [io.BytesIO(head), self._file, io.BytesIO(tail)]
        self._sent = 0

    def close(self):
        self._file.close()
