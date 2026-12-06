"""Secure credential storage using Windows Credential Manager on Windows."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(wintypes.BYTE)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class _WindowsCredentialBackend:
    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self):
        self._api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self._api.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
        self._api.CredWriteW.restype = wintypes.BOOL
        self._api.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))]
        self._api.CredReadW.restype = wintypes.BOOL
        self._api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._api.CredDeleteW.restype = wintypes.BOOL
        self._api.CredFree.argtypes = [ctypes.c_void_p]
        self._api.CredFree.restype = None

    @staticmethod
    def _target(service: str, name: str) -> str:
        if not service.strip() or not name.strip():
            raise ValueError("Credential service and name must be non-empty.")
        return f"{service}/{name}"

    def get(self, service: str, name: str) -> str | None:
        target = self._target(service, name)
        pointer = ctypes.POINTER(_CREDENTIALW)()
        if not self._api.CredReadW(target, self.CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == self.ERROR_NOT_FOUND:
                return None
            raise ctypes.WinError(error)
        try:
            credential = pointer.contents
            raw = ctypes.string_at(credential.CredentialBlob, credential.CredentialBlobSize)
            return raw.decode("utf-16-le")
        finally:
            self._api.CredFree(pointer)

    def set(self, service: str, name: str, secret: str) -> None:
        if not secret:
            raise ValueError("Credential cannot be empty.")
        target = self._target(service, name)
        raw = secret.encode("utf-16-le")
        if len(raw) > 2560:
            raise ValueError("Windows Credential Manager limits each credential blob to 2560 bytes.")
        blob = (wintypes.BYTE * len(raw)).from_buffer_copy(raw)
        credential = _CREDENTIALW(
            Flags=0,
            Type=self.CRED_TYPE_GENERIC,
            TargetName=target,
            Comment="Chess Assistant credential",
            CredentialBlobSize=len(raw),
            CredentialBlob=ctypes.cast(blob, ctypes.POINTER(wintypes.BYTE)),
            Persist=self.CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName=service,
        )
        if not self._api.CredWriteW(ctypes.byref(credential), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def delete(self, service: str, name: str) -> None:
        target = self._target(service, name)
        if not self._api.CredDeleteW(target, self.CRED_TYPE_GENERIC, 0):
            error = ctypes.get_last_error()
            if error != self.ERROR_NOT_FOUND:
                raise ctypes.WinError(error)


class CredentialStore:
    """Store secret values outside settings and the SQLite database."""

    def __init__(self, service: str = "ChessAssistant", legacy_service: str | None = None):
        self.service = service
        self.legacy_service = legacy_service
        if self.legacy_service is None and service == "ChessAssistant":
            self.legacy_service = "NVDAChessAssistant"
        if os.name == "nt":
            self._backend = _WindowsCredentialBackend()
        else:
            try:
                import keyring
            except ImportError as exc:
                raise RuntimeError("Install the optional 'security' dependency to use a platform credential vault.") from exc
            self._backend = keyring

    def get(self, name: str) -> str | None:
        if os.name == "nt":
            value = self._backend.get(self.service, name)
            return value if value is not None or not self.legacy_service else self._backend.get(self.legacy_service, name)
        value = self._backend.get_password(self.service, name)
        return value if value is not None or not self.legacy_service else self._backend.get_password(self.legacy_service, name)

    def set(self, name: str, secret: str) -> None:
        if os.name == "nt":
            self._backend.set(self.service, name, secret)
        else:
            self._backend.set_password(self.service, name, secret)

    def delete(self, name: str) -> None:
        if os.name == "nt":
            self._backend.delete(self.service, name)
            if self.legacy_service:
                self._backend.delete(self.legacy_service, name)
            return
        for service in (self.service, self.legacy_service):
            if not service:
                continue
            try:
                self._backend.delete_password(service, name)
            except self._backend.errors.PasswordDeleteError:
                pass
