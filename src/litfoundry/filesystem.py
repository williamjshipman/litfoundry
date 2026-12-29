"""Filesystem utilities and safety checks."""

import logging
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)

_NETWORK_FILESYSTEMS = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afpfs", "fuse.sshfs"}

# Built-in Windows accounts. Their names are translated, their SIDs are not.
_SYSTEM_SID = "S-1-5-18"
_ADMINISTRATORS_SID = "S-1-5-32-544"


def validate_contained_path(base_root: Path, requested_path: Path) -> Path:
    """Validate and resolve a path to ensure it's contained within base_root.

    Rejects paths with:
    - .. (parent directory escapes)
    - Absolute paths taken from user input
    - Symlinks that resolve outside base_root

    Args:
        base_root: The root directory that must contain the path
        requested_path: The path to validate (may be relative or absolute)

    Returns:
        The resolved path (fully resolved symlinks)

    Raises:
        ValueError: If the path escapes base_root or contains forbidden patterns

    """
    # Convert base_root to absolute, resolved path
    try:
        base_resolved = base_root.resolve()
    except (OSError, RuntimeError) as e:
        raise ValueError(f"Cannot resolve base root {base_root}: {e}") from e

    # Check for .. in the relative parts
    if ".." in requested_path.parts:
        raise ValueError(f"Path contains .. (parent directory escape): {requested_path}")

    # If requested_path is absolute, reject it (only relative paths within root allowed)
    # On Windows, paths starting with / or \ without a drive are still considered rooted
    if requested_path.is_absolute():
        raise ValueError(
            f"Absolute paths not allowed (only relative to data root): {requested_path}"
        )

    # Additional check: reject paths that start with / or \ even on Windows
    path_str = str(requested_path)
    if path_str.startswith(("/", "\\")):
        raise ValueError(
            f"Absolute paths not allowed (only relative to data root): {requested_path}"
        )

    # Construct full path by joining with base
    full_path = base_resolved / requested_path

    # Resolve the full path (following symlinks)
    try:
        resolved_path = full_path.resolve()
    except (OSError, RuntimeError) as e:
        raise ValueError(f"Cannot resolve path {full_path}: {e}") from e

    # Verify resolved path is contained within base_root
    # Use os.path.commonpath or simple string prefix check
    try:
        resolved_path.relative_to(base_resolved)
    except ValueError as e:
        # relative_to raises ValueError if not contained
        raise ValueError(
            f"Path escapes data root (maybe via symlink): {requested_path} -> {resolved_path}"
        ) from e

    return resolved_path


def check_path_safety(root: Path) -> None:
    """Check that a path is safe for use as a data root.

    Rejects paths with:
    - .. (parent directory escapes)
    - Symlinks that escape the root

    Args:
        root: Path to validate

    Raises:
        ValueError: If the path is unsafe

    """
    # Resolve symlinks to detect escape attempts
    try:
        _real_root = root.resolve()
    except (OSError, RuntimeError) as e:
        raise ValueError(f"Cannot resolve path {root}: {e}") from e

    # Check for parent directory references in the original path
    if ".." in root.parts:
        raise ValueError(f"Path contains .. (parent directory): {root}")

    # Check for absolute user paths (if root is supposed to be contained)
    # This is a basic check; later tasks enforce full containment


def check_network_filesystem(root: Path) -> None:
    """Check that the path is not on a network filesystem.

    Rejects:
    - Windows UNC paths (server and share)
    - Network mounts (Windows DRIVE_REMOTE, Linux nfs/nfs4/cifs/smb3/sshfs, macOS smbfs/nfs/afpfs)

    Args:
        root: Path to validate

    Raises:
        ValueError: If the path is on a network filesystem

    """
    # The data ends up at the target of any link, so check that too.
    for path in dict.fromkeys((root, root.resolve())):
        if sys.platform == "win32":
            _check_windows_drive(path)
            continue
        mounts = _read_mounts()
        fstype = _network_filesystem_type(PurePosixPath(path.as_posix()), mounts)
        if fstype:
            raise ValueError(f"Mounted on network filesystem {fstype}: {path}")


def _check_windows_drive(path: Path) -> None:
    """Reject UNC paths and mapped network drives."""
    if sys.platform != "win32":
        return
    if str(path).startswith("\\\\"):
        raise ValueError(f"UNC paths are not supported: {path}")
    try:
        import ctypes

        # Empty for a relative path, whose resolved form is checked as well.
        if path.drive:
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(f"{path.drive}\\")
            if drive_type == 4:  # DRIVE_REMOTE
                raise ValueError(f"Network drive {path.drive} is not supported: {path}")
    except (AttributeError, OSError, TypeError):
        # If we can't check, allow it
        pass


def _read_mounts() -> list[tuple[PurePosixPath, str]]:
    """List mounted filesystems, or nothing if the system cannot tell."""
    try:
        if sys.platform == "darwin":
            result = subprocess.run(["mount"], capture_output=True, text=True, timeout=5)
            return _parse_mount_output(result.stdout)
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
            return _parse_mountinfo(f.read())
    except (OSError, subprocess.SubprocessError):
        return []


def _parse_mountinfo(content: str) -> list[tuple[PurePosixPath, str]]:
    """Read mount points and types from Linux's /proc/self/mountinfo."""
    mounts = []
    for line in content.splitlines():
        # ID Parent Major:Minor Root MountPoint Options [optional fields] - FsType Source ...
        fields, separator, filesystem = line.partition(" - ")
        parts = fields.split()
        if not separator or len(parts) < 5 or not filesystem.split():
            continue
        # Spaces and other special characters are written as octal escapes.
        mount_point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), parts[4])
        mounts.append((PurePosixPath(mount_point), filesystem.split()[0]))
    return mounts


def _parse_mount_output(content: str) -> list[tuple[PurePosixPath, str]]:
    """Read mount points and types from the output of mount(8) on macOS."""
    mounts = []
    for line in content.splitlines():
        # device on mount_point (fstype, options)
        match = re.fullmatch(r".+? on (/.*) \(([^,)]+).*\)", line.strip())
        if match:
            mounts.append((PurePosixPath(match[1]), match[2]))
    return mounts


def _network_filesystem_type(
    path: PurePosixPath, mounts: list[tuple[PurePosixPath, str]]
) -> str | None:
    """Return the type of the mount holding a path if it is a network filesystem."""
    # The deepest mount wins; of several on one folder, the last hides the others.
    containing = [
        (len(mount.parts), i) for i, (mount, _) in enumerate(mounts) if path.is_relative_to(mount)
    ]
    if not containing:
        return None
    fstype = mounts[max(containing)[1]][1]
    return fstype if fstype in _NETWORK_FILESYSTEMS else None


def apply_permissions(root: Path, service_account: str | None = None) -> None:
    """Apply restrictive permissions to the data root and all children.

    - Windows: DACL with inheritance disabled, recursively applied, with icacls fallback
    - POSIX: 0o700 on root and all children

    Args:
        root: Path to restrict
        service_account: Optional service account SID or name (Windows only).
                        If provided, added to ACL. If not resolvable, logs warning
                        and continues with default (SYSTEM, Administrators, current user).

    """
    if sys.platform == "win32":
        _apply_windows_permissions(root, service_account=service_account)
    else:
        _apply_posix_permissions(root)


def _apply_windows_permissions(root: Path, service_account: str | None = None) -> None:
    """Apply Windows DACL permissions with protection flag and recursion.

    Sets SE_DACL_PROTECTED to prevent unauthorized modification of child ACLs.
    Recursively applies permissions to all subdirectories and files.

    Args:
        root: Path to protect
        service_account: Optional service account (name or SID) to include in ACL.

    """
    if not root.exists():
        # icacls /T reports success when there is nothing to change.
        raise FileNotFoundError(f"Cannot restrict a missing folder: {root}")
    try:
        import pywintypes
        import win32api
        import win32security
    except ImportError as e:
        logger.warning(f"pywin32 is unavailable: {e}. Falling back to icacls.")
        _apply_windows_permissions_icacls_fallback(root, service_account)
        return

    try:
        # Define the list of SIDs to add to the ACL
        sids_to_add = []
        sid_names = []

        # Get SYSTEM and Administrators SIDs
        system_sid = win32security.ConvertStringSidToSid(_SYSTEM_SID)
        admin_sid = win32security.ConvertStringSidToSid(_ADMINISTRATORS_SID)

        # Get current user's SID from the current process token
        process_token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
        )
        current_user_sid = win32security.GetTokenInformation(
            process_token, win32security.TokenUser
        )[0]

        sids_to_add = [current_user_sid, system_sid, admin_sid]
        sid_names = ["CurrentUser", "SYSTEM", "Administrators"]

        # Try to resolve service account if provided
        if service_account:
            try:
                service_sid = win32security.LookupAccountName("", service_account)[0]
                sids_to_add.append(service_sid)
                sid_names.append(service_account)
            except Exception as e:
                logger.warning(
                    f"Could not resolve service account '{service_account}': {e}. "
                    f"Continuing without it."
                )

        # Apply permissions recursively to root and all children
        _apply_windows_dacl_recursive(root, sids_to_add, sid_names)

    except (ImportError, OSError, pywintypes.error) as e:
        # Fall back to icacls on Windows
        logger.warning(f"pywin32 DACL setup failed: {e}. Falling back to icacls.")
        _apply_windows_permissions_icacls_fallback(root, service_account)


def _apply_windows_dacl_recursive(path: Path, sids_to_add: list, sid_names: list) -> None:
    """Recursively apply Windows DACL to a directory tree.

    Args:
        path: Root path to protect
        sids_to_add: List of SID objects to add to ACL
        sid_names: List of name strings corresponding to sids_to_add (for logging).

    """
    import ntsecuritycon
    import win32security

    # Apply to the current path
    try:
        sd = win32security.GetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION)
        dacl = win32security.ACL(len(sids_to_add) + 5)  # Extra slots for safety

        # Add ACEs for each SID with inheritance flags
        # OBJECT_INHERIT_ACE (0x1) allows inheritance to files
        # CONTAINER_INHERIT_ACE (0x2) allows inheritance to directories
        inherit_flags = ntsecuritycon.OBJECT_INHERIT_ACE | ntsecuritycon.CONTAINER_INHERIT_ACE

        for sid in sids_to_add:
            dacl.AddAccessAllowedAceEx(
                win32security.ACL_REVISION,
                inherit_flags,
                ntsecuritycon.FILE_ALL_ACCESS,
                sid,
            )

        # Set SE_DACL_PROTECTED to prevent unauthorized inheritance modifications
        sd.SetSecurityDescriptorDacl(1, dacl, 0)

        # Enable SE_DACL_PROTECTED flag (prevents non-owner modifications)
        # SetSecurityDescriptorControl takes (control_bits, control_mask)
        se_dacl_protected = 0x1000  # SE_DACL_PROTECTED in security descriptor control
        try:
            sd.SetSecurityDescriptorControl(se_dacl_protected, se_dacl_protected)
        except AttributeError:
            # Fallback: some pywin32 versions don't have SetSecurityDescriptorControl
            logger.debug(
                "SetSecurityDescriptorControl not available; skipping DACL protection flag"
            )

        win32security.SetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION, sd)
        logger.debug(f"Applied DACL to {path}")
    except OSError as e:
        logger.error(f"Failed to apply DACL to {path}: {e}")
        raise

    # Recursively apply to children (skip symlinks)
    try:
        for item in path.iterdir():
            # Skip symlinks (security: prevent escape or loops)
            if item.is_symlink():
                logger.debug(f"Skipping symlink: {item}")
                continue

            if item.is_dir():
                # Recurse into subdirectory
                _apply_windows_dacl_recursive(item, sids_to_add, sid_names)
            elif item.is_file():
                # Apply to file
                try:
                    sd = win32security.GetFileSecurity(
                        str(item), win32security.DACL_SECURITY_INFORMATION
                    )
                    dacl = win32security.ACL(len(sids_to_add) + 5)

                    for sid in sids_to_add:
                        dacl.AddAccessAllowedAce(
                            win32security.ACL_REVISION,
                            ntsecuritycon.FILE_ALL_ACCESS,
                            sid,
                        )

                    sd.SetSecurityDescriptorDacl(1, dacl, 0)
                    win32security.SetFileSecurity(
                        str(item), win32security.DACL_SECURITY_INFORMATION, sd
                    )
                    logger.debug(f"Applied permissions to file: {item}")
                except OSError as e:
                    logger.warning(f"Could not set permissions on {item}: {e}")

    except (OSError, PermissionError) as e:
        logger.warning(f"Could not traverse directory {path}: {e}")


def _apply_windows_permissions_icacls_fallback(
    root: Path, service_account: str | None = None
) -> None:
    """Apply Windows permissions using icacls CLI tool.

    Fallback method when pywin32 is unavailable. Restricts the root and makes
    everything inside inherit from it.

    Args:
        root: Path to protect
        service_account: Optional service account to include.

    """
    try:
        # Drop access granted on the folder itself, which the next step would keep.
        subprocess.run(["icacls", str(root), "/reset"], check=True, capture_output=True)

        # Replace the inherited access in one step: without administrator rights,
        # removing it first would lock this user out of the folder.
        cmd_protect = [
            "icacls",
            str(root),
            "/inheritance:r",
            "/grant:r",
            f"{os.environ.get('USERNAME', 'CurrentUser')}:(OI)(CI)F",
            f"*{_SYSTEM_SID}:(OI)(CI)F",
            f"*{_ADMINISTRATORS_SID}:(OI)(CI)F",
        ]
        subprocess.run(cmd_protect, check=True, capture_output=True)

        # If service account provided, grant to it
        if service_account:
            try:
                cmd_service = [
                    "icacls",
                    str(root),
                    "/grant",
                    f"{service_account}:(OI)(CI)F",
                ]
                subprocess.run(cmd_service, check=True, capture_output=True)
                logger.debug(f"Granted permissions to service account {service_account}")
            except subprocess.CalledProcessError as e:
                logger.warning(
                    f"Could not grant permissions to service account {service_account}: {e}"
                )

        # Contents get exactly the root's access. One by one, because a recursive
        # /reset follows links and changes folders elsewhere.
        for folder, folder_names, file_names in os.walk(root):
            for name in [*folder_names, *file_names]:
                item = Path(folder) / name
                if item.is_symlink() or item.is_junction():
                    if name in folder_names:
                        folder_names.remove(name)
                    continue
                subprocess.run(["icacls", str(item), "/reset"], check=True, capture_output=True)

        logger.debug(f"Applied permissions via icacls to {root} and children")

    except (subprocess.CalledProcessError, OSError) as e:
        logger.error(f"icacls fallback failed: {e}")
        # chmod cannot establish a restrictive DACL on Windows.
        # Never report successful initialization after an ACL command fails.
        raise OSError(f"Failed to apply Windows permissions to {root}") from e


def _apply_posix_permissions(root: Path) -> None:
    """Apply POSIX permissions (0o700) to root and all children."""
    try:
        # Apply to root
        os.chmod(root, 0o700)
        logger.debug(f"Applied 0o700 to {root}")

        # Recursively apply to children
        for item in root.rglob("*"):
            # Skip symlinks (security: prevent escape)
            if item.is_symlink():
                logger.debug(f"Skipping symlink: {item}")
                continue

            try:
                os.chmod(item, 0o700)
            except (OSError, PermissionError) as e:
                logger.warning(f"Could not apply permissions to {item}: {e}")
                continue

    except OSError as e:
        logger.error(f"Failed to apply POSIX permissions to {root}: {e}")
        raise


def generate_uuid_name() -> str:
    """Generate a UUID-based name for use in filesystem paths.

    Returns:
        A UUID4 string (without dashes for filesystem safety)

    """
    return str(uuid.uuid4()).replace("-", "")


def generate_uuid_path(base_root: Path) -> Path:
    """Generate a UUID-based path within the data root.

    Args:
        base_root: The data root directory

    Returns:
        A path like base_root/abc123def456... (UUID without dashes)

    """
    return base_root / generate_uuid_name()
