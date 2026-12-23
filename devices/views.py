"""Views for devices app."""

import json
import logging
import uuid

from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from library.models import Setting, System
from library.slugs import reserved_words, unique_slug

from .models import Device, DevicePreset, validate_device_config

logger = logging.getLogger(__name__)


def _posted_transfer_settings(post) -> dict:
    """Transfer settings from the device form, for ``Device.apply_transfer_settings``.

    An unchecked checkbox is not posted, so a missing ``transfer_anonymous``
    means off. Credential inputs are disabled (not posted) while Anonymous is
    on, which leaves the stored credentials in place.
    """
    return {**post.dict(), "transfer_anonymous": "transfer_anonymous" in post}


def _populate_and_validate_device_form(device: Device, post) -> tuple[str | None, str]:
    """Populate an unsaved/in-memory Device from form POST and validate all fields.

    Never calls ``device.save()``. Returns ``(error, raw_system_paths_json)``.
    """
    device.name = post.get("name", "").strip()
    device.description = post.get("description", "").strip()
    device.root_path = post.get("root_path", "Roms/").strip()
    device.has_wifi = post.get("has_wifi") == "on"

    system_paths_json = post.get("system_paths", "{}").strip()
    json_error: str | None = None
    try:
        device.system_paths = (
            json.loads(system_paths_json) if system_paths_json else {}
        )
    except json.JSONDecodeError:
        json_error = "Invalid JSON in system paths"

    transfer_error: str | None = None
    if device.has_wifi:
        try:
            device.apply_transfer_settings(_posted_transfer_settings(post))
        except ValueError as exc:
            transfer_error = str(exc)
    else:
        device.clear_transfer_config()

    device.include_images = post.get("include_images") == "on"
    width_error: str | None = None
    if device.include_images:
        device.image_type = post.get("image_type", Device.IMAGE_TYPE_COVER).strip()
        device.image_path_template = post.get("image_path_template", "").strip()
        raw_width = post.get("image_max_width", "").strip()
        if raw_width:
            try:
                device.image_max_width = int(raw_width)
            except ValueError:
                width_error = "Invalid max image width"
        else:
            device.image_max_width = None
    else:
        device.image_type = Device.IMAGE_TYPE_COVER
        device.image_path_template = ""
        device.image_max_width = None

    if not device.name:
        return "Name is required", system_paths_json
    if json_error:
        return json_error, system_paths_json
    if transfer_error:
        return transfer_error, system_paths_json
    if width_error:
        return width_error, system_paths_json

    try:
        validate_device_config(
            {
                "name": device.name,
                "description": device.description,
                "root_path": device.root_path,
                "system_paths": device.system_paths,
                "has_wifi": device.has_wifi,
                "transfer_type": device.transfer_type,
                "transfer_host": device.transfer_host,
                "transfer_port": device.transfer_port,
                "transfer_user": device.transfer_user,
                "transfer_password": device.transfer_password,
                "transfer_anonymous": device.transfer_anonymous,
                "transfer_path_prefix": device.transfer_path_prefix,
                "include_images": device.include_images,
                "image_type": device.image_type,
                "image_path_template": device.image_path_template,
                "image_max_width": device.image_max_width,
            }
        )
    except ValueError as exc:
        return str(exc), system_paths_json

    return None, system_paths_json


def _render_form_error(
    request,
    device: Device,
    stored_password: str,
    error: str,
    system_paths_json: str,
    systems,
) -> HttpResponse:
    """Re-render the device form with the posted values and ``error``.

    Passwords are never rendered back, so the form describes the password that
    is actually stored (``stored_password``, encrypted) and asks again for one
    typed into this rejected POST.
    """
    password_not_saved = device.has_wifi and bool(request.POST.get("transfer_password"))
    device._transfer_password = stored_password
    context = {
        "device": device,
        "systems": systems,
        "error": error,
        "system_paths_json": system_paths_json,
        "password_not_saved": password_not_saved,
    }
    return render(request, "devices/device_form.html", context)


def device_list(request):
    """List all devices."""
    devices = Device.objects.all()
    return render(request, "devices/device_list.html", {"devices": devices})


def device_create(request):
    """Create a new device."""
    systems = System.objects.all().order_by("name")

    if request.method == "POST":
        device = Device()
        error, system_paths_json = _populate_and_validate_device_form(
            device, request.POST
        )
        if error:
            return _render_form_error(
                request, device, "", error, system_paths_json, systems
            )

        device.slug = unique_slug(
            Device, device.name, "device", reserved=reserved_words("devices.urls")
        )
        device.save()
        return redirect("devices:device_list")

    return render(request, "devices/device_form.html", {"systems": systems})


def device_edit(request, slug):
    """Edit an existing device."""
    device = get_object_or_404(Device, slug=slug)
    systems = System.objects.all().order_by("name")

    if request.method == "POST":
        stored_password = device._transfer_password
        error, system_paths_json = _populate_and_validate_device_form(
            device, request.POST
        )
        if error:
            return _render_form_error(
                request, device, stored_password, error, system_paths_json, systems
            )

        device.save()
        return redirect("devices:device_list")

    context = {
        "device": device,
        "systems": systems,
        "system_paths_json": json.dumps(device.system_paths, indent=2),
    }
    return render(request, "devices/device_form.html", context)


@require_POST
def device_delete(request, slug):
    """Delete a device."""
    device = get_object_or_404(Device, slug=slug)
    device_pk = device.pk
    device.delete()

    setting = Setting.objects.filter(key="default_device_id").first()
    if setting is not None:
        try:
            if int(setting.value) == device_pk:
                setting.delete()
        except (ValueError, TypeError):
            pass

    if request.headers.get("HX-Request"):
        return HttpResponse(
            status=200, headers={"HX-Redirect": reverse("devices:device_list")}
        )
    return redirect("devices:device_list")


def export_device(request, slug):
    """Export device as JSON."""
    from .serializers import export_device as serialize_export

    device = get_object_or_404(Device, slug=slug)
    data = serialize_export(device)

    response = HttpResponse(
        json.dumps(data, indent=2),
        content_type="application/json",
    )
    response["Content-Disposition"] = f'attachment; filename="{device.slug}.json"'
    return response


def import_device(request):
    """Import device from JSON file or URL.

    For URL imports, redirects to a preview page before committing.
    For file uploads, imports directly (existing behavior).
    """
    from romhoard.url_fetch import (
        MAX_JSON_SIZE_BYTES,
        URLFetchError,
        fetch_json_from_url,
    )

    from .serializers import ImportError as SerializerImportError
    from .serializers import import_device as serialize_import
    from .serializers import validate_import_data

    if request.method == "POST":
        url = request.POST.get("url", "").strip()
        overwrite = request.POST.get("overwrite") == "on"

        # URL import - fetch and show preview
        if url:
            try:
                data = fetch_json_from_url(url)
                validate_import_data(data)

                # Store in session for preview
                token = uuid.uuid4().hex
                request.session[f"import_device_{token}"] = {
                    "data": data,
                    "url": url,
                    "overwrite": overwrite,
                }

                return redirect("devices:import_device_preview", token=token)

            except URLFetchError as e:
                context = {"error": f"Failed to fetch URL: {e}"}
                return render(request, "devices/import.html", context)
            except SerializerImportError as e:
                context = {"error": str(e)}
                return render(request, "devices/import.html", context)

        # File upload - import directly (existing behavior)
        if "file" not in request.FILES:
            context = {"error": "Please provide a file or URL"}
            return render(request, "devices/import.html", context)

        file = request.FILES["file"]
        max_mb = MAX_JSON_SIZE_BYTES // 1024 // 1024
        if file.size is not None and file.size > MAX_JSON_SIZE_BYTES:
            context = {"error": f"File too large (max {max_mb}MB)"}
            return render(request, "devices/import.html", context)

        raw = file.read(MAX_JSON_SIZE_BYTES + 1)
        if len(raw) > MAX_JSON_SIZE_BYTES:
            context = {"error": f"File too large (max {max_mb}MB)"}
            return render(request, "devices/import.html", context)

        try:
            data = json.loads(raw.decode("utf-8"))
            serialize_import(data, overwrite=overwrite)
            return redirect("devices:device_list")
        except (UnicodeDecodeError, json.JSONDecodeError):
            context = {"error": "Invalid JSON file"}
            return render(request, "devices/import.html", context)
        except SerializerImportError as e:
            context = {"error": str(e)}
            return render(request, "devices/import.html", context)

    return render(request, "devices/import.html")


def import_device_preview(request, token):
    """Preview and confirm URL import for a device."""
    from .serializers import ImportError as SerializerImportError
    from .serializers import import_device as serialize_import

    session_key = f"import_device_{token}"
    session_data = request.session.get(session_key)

    if not session_data:
        messages.error(request, "Import session expired. Please try again.")
        return redirect("devices:import_device")

    data = session_data["data"]
    url = session_data["url"]
    overwrite = session_data["overwrite"]

    device_data = data.get("device", {})
    slug = device_data.get("slug", "")

    # Check if device already exists
    existing = Device.objects.filter(slug=slug).first() if slug else None

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "cancel":
            # Clean up session and return to import page
            del request.session[session_key]
            return redirect("devices:import_device")

        if action == "confirm":
            # Check if overwrite was selected on this page
            if request.POST.get("overwrite"):
                overwrite = True

            # Perform the import
            try:
                device = serialize_import(data, overwrite=overwrite)

                # Clean up session
                del request.session[session_key]

                messages.success(
                    request, f"Successfully imported device '{device.name}'"
                )
                return redirect("devices:device_list")
            except SerializerImportError as e:
                # Clean up session on error too
                del request.session[session_key]
                messages.error(request, str(e))
                return redirect("devices:import_device")

    # Count system paths
    system_paths = device_data.get("system_paths", {})
    system_paths_count = len(system_paths)

    context = {
        "token": token,
        "url": url,
        "overwrite": overwrite,
        "device_data": device_data,
        "system_paths_count": system_paths_count,
        "existing_device": existing,
    }
    return render(request, "devices/import_preview.html", context)


@require_POST
def set_default_device(request):
    """Set the default device for downloads/transfers."""
    device_id = request.POST.get("device_id")

    if device_id:
        try:
            device_id = int(device_id)
            # Verify it exists
            Device.objects.get(pk=device_id)

            Setting.objects.update_or_create(
                key="default_device_id", defaults={"value": device_id}
            )
        except (ValueError, Device.DoesNotExist):
            return JsonResponse(
                {"success": False, "error": "Invalid device"}, status=400
            )
    else:
        # Clear default
        Setting.objects.filter(key="default_device_id").delete()

    return JsonResponse({"success": True})


def device_picker(request):
    """HTMX partial for device picker dropdown."""
    transfer_only = request.GET.get("transfer_only") == "1"

    query = Device.objects.order_by("name")

    # Filter by has_wifi for transfer mode
    if transfer_only:
        query = query.filter(has_wifi=True)

    devices = list(query)
    device_ids = {d.pk for d in devices}

    # Get default device from settings (only if present in returned devices)
    default_device_id = None
    try:
        setting = Setting.objects.get(key="default_device_id")
        candidate_id = int(setting.value)
        if candidate_id in device_ids:
            default_device_id = candidate_id
    except (Setting.DoesNotExist, ValueError, TypeError):
        pass

    context = {
        "devices": devices,
        "default_device_id": default_device_id,
        "transfer_only": transfer_only,
    }
    return render(request, "devices/_device_picker.html", context)


def device_transfer_config(request, device_id):
    """HTMX partial for device transfer configuration form."""
    device = get_object_or_404(Device, pk=device_id)

    context = {
        "device": device,
    }
    return render(request, "devices/_transfer_config_form.html", context)


@require_POST
def test_transfer_connection(request):
    """Test FTP/SFTP connection with provided credentials.

    Accepts POST with transfer config parameters and returns JSON result.
    """
    from library.send import FTPClient, SFTPClient

    transfer_type = request.POST.get("transfer_type", "").strip()
    transfer_host = request.POST.get("transfer_host", "").strip()
    transfer_port = request.POST.get("transfer_port", "").strip()
    transfer_user = request.POST.get("transfer_user", "").strip()
    transfer_password = request.POST.get("transfer_password", "")
    transfer_anonymous = request.POST.get("transfer_anonymous", "").lower() in (
        "true",
        "1",
        "on",
    )
    transfer_path_prefix = request.POST.get("transfer_path_prefix", "").strip()

    # Validate required fields
    if not transfer_type:
        return JsonResponse(
            {"success": False, "error": "Transfer protocol is required"}
        )
    if not transfer_host:
        return JsonResponse({"success": False, "error": "Host is required"})

    # Determine and validate port
    if transfer_port:
        try:
            port = int(transfer_port)
        except ValueError:
            return JsonResponse({"success": False, "error": "Invalid port number"})
        if not 1 <= port <= 65535:
            return JsonResponse(
                {"success": False, "error": "Port must be between 1 and 65535"}
            )
    else:
        # Default ports
        port = 22 if transfer_type == "sftp" else 21

    # Optional saved device fallback for password and root_path
    device = None
    raw_device_id = request.POST.get("device_id", "").strip()
    if raw_device_id:
        try:
            device = Device.objects.filter(pk=int(raw_device_id)).first()
        except ValueError:
            device = None

    effective_password = transfer_password
    if not effective_password and device is not None:
        effective_password = device.transfer_password

    if "root_path" in request.POST:
        root_path = request.POST.get("root_path", "").strip()
    elif device is not None:
        root_path = device.root_path
    else:
        root_path = ""

    # Create appropriate client
    logger.info(f"Testing {transfer_type.upper()} connection to {transfer_host}:{port}")
    try:
        if transfer_type == "sftp":
            client = SFTPClient(
                host=transfer_host,
                port=port,
                user=transfer_user,
                password=effective_password,
            )
        elif transfer_type in ("ftp", "ftps"):
            # Use empty credentials for anonymous FTP
            user = "" if transfer_anonymous else transfer_user
            password = "" if transfer_anonymous else effective_password
            client = FTPClient(
                host=transfer_host,
                port=port,
                user=user,
                password=password,
                use_tls=(transfer_type == "ftps"),
            )
        else:
            logger.warning(f"Unknown transfer type requested: {transfer_type}")
            return JsonResponse(
                {"success": False, "error": f"Unknown transfer type: {transfer_type}"}
            )

        try:
            # Test connection
            success, error = client.connect()
            if not success:
                logger.warning(
                    f"Connection test failed for {transfer_type.upper()} "
                    f"{transfer_host}:{port}: {error}"
                )
                return JsonResponse(
                    {"success": False, "error": f"Connection failed: {error}"}
                )

            # Test write permissions at the effective ROM transfer path
            probe = Device(
                transfer_path_prefix=transfer_path_prefix,
                root_path=root_path,
            )
            test_path = probe.get_effective_transfer_path(".romhoard_test")
            success, error = client.test_write(test_path)

            if not success:
                logger.warning(
                    f"Write test failed for {transfer_type.upper()} "
                    f"{transfer_host}:{port} at {test_path}: {error}"
                )
                return JsonResponse(
                    {"success": False, "error": f"Write test failed: {error}"}
                )
        finally:
            client.close()

        logger.info(
            f"Connection test successful for {transfer_type.upper()} "
            f"{transfer_host}:{port}"
        )
        return JsonResponse({"success": True})

    except Exception as e:
        logger.exception(
            f"Unexpected error testing {transfer_type.upper()} "
            f"connection to {transfer_host}:{port}"
        )
        return JsonResponse({"success": False, "error": str(e)})


# Preset API endpoints


def preset_list(request):
    """Return list of available device presets as JSON."""
    presets = DevicePreset.objects.all()
    data = [
        {
            "slug": p.slug,
            "name": p.name,
            "description": p.description,
            "tags": p.tags,
            "has_folders": p.has_folders,
            "has_images": p.has_images,
            "has_transfer": p.has_transfer,
            "is_builtin": p.is_builtin,
        }
        for p in presets
    ]
    return JsonResponse({"presets": data})


def preset_detail(request, slug):
    """Return full preset configuration as JSON."""
    preset = get_object_or_404(DevicePreset, slug=slug)
    data = {
        "slug": preset.slug,
        "name": preset.name,
        "description": preset.description,
        "tags": preset.tags,
        "folders": preset.folders_config,
        "images": preset.images_config,
        "transfer": preset.transfer_config,
    }
    return JsonResponse(data)
