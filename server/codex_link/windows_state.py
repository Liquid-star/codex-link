"""Keep Windows gateway state local to the current Windows account."""
import stat

import ntsecuritycon
import win32security

from .windows_ipc import current_sid


def _owned(path, regular_file=False):
    info = path.lstat()
    if (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(info.st_mode) if regular_file else stat.S_ISDIR(info.st_mode))):
        raise PermissionError("Invalid Windows gateway state path")
    security = win32security.GetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT, win32security.OWNER_SECURITY_INFORMATION)
    sid = current_sid()
    if security.GetSecurityDescriptorOwner() != sid:
        raise PermissionError("Windows gateway state belongs to another user")
    return sid


def private_state_dir(path):
    sid = _owned(path)
    acl = win32security.ACL()
    acl.AddAccessAllowedAceEx(win32security.ACL_REVISION,
        win32security.OBJECT_INHERIT_ACE | win32security.CONTAINER_INHERIT_ACE,
        ntsecuritycon.FILE_ALL_ACCESS, sid)
    win32security.SetNamedSecurityInfo(
        str(path), win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None, None, acl, None)
    return path


def check_state_file(path, *, private=False):
    sid = _owned(path, regular_file=True)
    if private:
        security = win32security.GetNamedSecurityInfo(
            str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
        acl = security.GetSecurityDescriptorDacl()
        if acl is None or acl.GetAceCount() != 1 or acl.GetAce(0)[-1] != sid:
            raise PermissionError("Windows gateway state file has a shared ACL")
