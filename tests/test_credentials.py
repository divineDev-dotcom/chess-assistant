import ctypes

import pytest

from chess_assistant.credentials import _CREDENTIALW, _WindowsCredentialBackend


class FakeCredentialApi:
    def __init__(self):
        self.record = None
        self.blob = None
        self.target = None
        self.freed = False
        self.deleted = None

    def CredWriteW(self, pointer, flags):
        assert flags == 0
        self.record = _CREDENTIALW.from_buffer_copy(ctypes.cast(pointer, ctypes.POINTER(_CREDENTIALW)).contents)
        self.target = self.record.TargetName
        self.blob = ctypes.string_at(self.record.CredentialBlob, self.record.CredentialBlobSize)
        byte_type = type(self.record.CredentialBlob)._type_
        self.buffer = (byte_type * len(self.blob)).from_buffer_copy(self.blob)
        self.record.CredentialBlob = ctypes.cast(self.buffer, ctypes.POINTER(byte_type))
        return 1

    def CredReadW(self, target, credential_type, flags, output):
        assert target == "TestService/api_key"
        assert credential_type == 1
        assert flags == 0
        ctypes.cast(output, ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)))[0] = ctypes.pointer(self.record)
        return 1

    def CredDeleteW(self, target, credential_type, flags):
        self.deleted = (target, credential_type, flags)
        return 1

    def CredFree(self, _pointer):
        self.freed = True


def test_windows_credential_backend_round_trip_without_os_write():
    api = FakeCredentialApi()
    backend = _WindowsCredentialBackend.__new__(_WindowsCredentialBackend)
    backend._api = api
    backend.set("TestService", "api_key", "secret-value")
    assert api.target == "TestService/api_key"
    assert api.blob.decode("utf-16-le") == "secret-value"
    assert backend.get("TestService", "api_key") == "secret-value"
    assert api.freed
    backend.delete("TestService", "api_key")
    assert api.deleted == ("TestService/api_key", 1, 0)


def test_windows_credential_backend_enforces_windows_blob_limit():
    backend = _WindowsCredentialBackend.__new__(_WindowsCredentialBackend)
    backend._api = FakeCredentialApi()
    with pytest.raises(ValueError, match="2560 bytes"):
        backend.set("TestService", "api_key", "x" * 1281)
