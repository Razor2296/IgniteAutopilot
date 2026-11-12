"""User-facing engine text in English and Spanish (errors in the window, activity log, emails).

The language is the profile language (`AUTOPILOT_LANGUAGE`): the installer writes it from the
language picked at install time and the window's Personalizar toggle changes it. Text meant only
for the model (tool results, the system prompt) stays in English; the model answers in the user's language.
"""

from typing import Any

from backend.core.logging_setup import get_logger
from backend.core.settings import get_settings, save_user_setting

logger = get_logger("i18n")

SUPPORTED_LANGUAGES = ("en", "es")
"""Languages the window, the engine messages and the installer offer."""

DEFAULT_LANGUAGE = "en"
"""Fallback when the profile language is not supported."""

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "status_ok": "done", "status_error": "failed", "status_denied": "denied",
        "more_items": "… and {count} more",
        "approval_denied": "denied by you", "approval_user": "approved by you",
        "approval_for_me": "approved by 'Approve for me'", "approval_auto": "automatic",
        "max_steps": "I stopped after {steps} steps. Tell me if I should continue.",
        "schedule_nothing_new": "Scheduled run done: nothing new.",
        "report_kind_watcher": "Automatic alerts", "report_kind_run": "Tasks", "report_kind_action": "Agent actions",
        "report_none": "No {kinds} in the last {hours} h.",
        "report_header": "Activity of the last {hours} h ({count} records)",
        "report_subject": "{kinds} · last {hours} h ({count})",
        "empty_reply": "The model returned an empty answer after the last step. Tell me if I should continue.",
        "internal_error": "Internal error: {name}",
        "action_detail": (
            "Task: {task}\nConnector: {server} · Tool: {tool}\nRisk: {risk} · Approval: {approval}\n"
            "Result: {status} · Duration: {seconds:.1f} s\n\nInput:\n{input}\n\nOutput:\n{output}"
        ),
        "run_done": "Completed", "run_failed": "Failed", "run_cancelled": "Cancelled",
        "run_none": "none", "run_whole_pc": "the whole computer", "run_voice": " · voice",
        "run_for_me": " · Approve for me", "run_no_answer": "(no answer)", "run_attached": "Attachments: {names}\n",
        "run_detail": (
            "Instruction: {text}\n{attached}Model: {model} · Project: {project}{voice}{for_me}\n\n"
            "Actions ({count}, {changed} with changes):\n{lines}\n\nAnswer: {answer}"
        ),
        "brain_unknown_provider": "Unknown provider: {provider}",
        "brain_failed": "{name} did not respond: {detail}",
        "brain_not_configured": "{name} is not configured ({key_name} is missing).",
        "brain_azure_not_configured": "Azure OpenAI is not configured (endpoint or key missing).",
        "ignite_title": "Ignite API processed {name}", "ignite_a_file": "a file", "ignite_unnamed": "(unnamed)",
        "ignite_detail": "File: {name} ({kind}, {size_kb:.0f} KB)\nTemplate: {template} · Model: {model}\nDuration: {seconds:.1f}s · Tokens: {tokens}\n",
        "ignite_fields": "\nExtracted fields:\n",
        "folder_title": "{new} new, {changed} changed in {folder}", "folder_detail": "Folder: {folder}\n",
        "health_disk": "Disk {mount} {percent:.0f}%", "alert_disk": "Disk {mount} at {percent:.0f}%",
        "alert_ram": "RAM at {percent:.0f}%",
        "watch_not_connected": "{tool} is not connected",
        "watch_needs_approval": "{tool} is {risk}; a watcher only runs tools that need no approval",
        "voice_bad_format": "Unsupported audio format: {mime}", "voice_unknown": "unknown",
        "voice_damaged": "The audio arrived damaged.", "voice_empty": "The voice note is empty.",
        "voice_too_long": "The voice note is too long.",
        "voice_not_configured": "Transcription is not configured (GEMINI-API-KEY is missing).",
        "voice_failed": "I could not transcribe the voice note. Please try again.",
        "model_unavailable": "Model not available: {model}",
        "setup_busy": "A setup step is already running.",
        "restart_unavailable": "Restart is not available in this mode.",
        "restart_busy": "Wait for the running task to finish.",
        "attach_not_saved": "I could not register the attachment.", "attach_invalid": "Invalid path: {path}",
        "attach_missing": "Does not exist: {path}",
        "attach_drive": "I can't attach a whole drive ({path}); choose a folder.",
        "attach_damaged": "The file arrived damaged; attach it again.",
        "attach_too_big": "The file is over {mb} MB; attach it from its folder.",
        "attach_upload_failed": "I could not save the attached file.",
        "setup_install_first": "Install Azure CLI first.",
        "setup_login_timeout": "Sign-in did not finish in time; try again.",
        "setup_login_failed": "Could not sign in: {detail}", "setup_no_detail": "no detail",
        "setup_no_winget": "winget is not available on this PC; download Azure CLI with the link.",
        "setup_install_failed": "The Azure CLI install did not finish; download it with the link.",
        "setup_not_installed": "Azure CLI was not installed (was the Windows prompt cancelled?); try again or use the link.",
    },
    "es": {
        "status_ok": "hecho", "status_error": "falló", "status_denied": "denegado",
        "more_items": "… y {count} más",
        "approval_denied": "denegada por ti", "approval_user": "aprobada por ti",
        "approval_for_me": "aprobada por 'Aprobar por mí'", "approval_auto": "automática",
        "max_steps": "Me detuve tras {steps} pasos. Dime si continúo.",
        "schedule_nothing_new": "Corrida programada lista: nada nuevo.",
        "report_kind_watcher": "Avisos automáticos", "report_kind_run": "Tareas", "report_kind_action": "Acciones del agente",
        "report_none": "Sin {kinds} en las últimas {hours} h.",
        "report_header": "Actividad de las últimas {hours} h ({count} registros)",
        "report_subject": "{kinds} · últimas {hours} h ({count})",
        "empty_reply": "El modelo devolvió una respuesta vacía después del último paso. Dime si continúo.",
        "internal_error": "Error interno: {name}",
        "action_detail": (
            "Tarea: {task}\nConector: {server} · Herramienta: {tool}\nRiesgo: {risk} · Aprobación: {approval}\n"
            "Resultado: {status} · Duración: {seconds:.1f} s\n\nEntrada:\n{input}\n\nSalida:\n{output}"
        ),
        "run_done": "Completada", "run_failed": "Falló", "run_cancelled": "Cancelada",
        "run_none": "ninguna", "run_whole_pc": "todo el equipo", "run_voice": " · voz",
        "run_for_me": " · Aprobar por mí", "run_no_answer": "(sin respuesta)", "run_attached": "Adjuntos: {names}\n",
        "run_detail": (
            "Instrucción: {text}\n{attached}Modelo: {model} · Proyecto: {project}{voice}{for_me}\n\n"
            "Acciones ({count}, {changed} con cambios):\n{lines}\n\nRespuesta: {answer}"
        ),
        "brain_unknown_provider": "Proveedor desconocido: {provider}",
        "brain_failed": "{name} no respondió: {detail}",
        "brain_not_configured": "{name} no está configurado (falta {key_name}).",
        "brain_azure_not_configured": "Azure OpenAI no está configurado (endpoint o clave faltante).",
        "ignite_title": "Ignite API procesó {name}", "ignite_a_file": "un archivo", "ignite_unnamed": "(sin nombre)",
        "ignite_detail": "Archivo: {name} ({kind}, {size_kb:.0f} KB)\nPlantilla: {template} · Modelo: {model}\nDuración: {seconds:.1f}s · Tokens: {tokens}\n",
        "ignite_fields": "\nCampos extraídos:\n",
        "folder_title": "{new} nuevo(s), {changed} modificado(s) en {folder}", "folder_detail": "Carpeta: {folder}\n",
        "health_disk": "Disco {mount} {percent:.0f}%", "alert_disk": "Disco {mount} al {percent:.0f}%",
        "alert_ram": "RAM al {percent:.0f}%",
        "watch_not_connected": "{tool} no está conectado",
        "watch_needs_approval": "{tool} es {risk}; un vigilante solo ejecuta herramientas que no piden aprobación",
        "voice_bad_format": "Formato de audio no soportado: {mime}", "voice_unknown": "desconocido",
        "voice_damaged": "El audio llegó dañado.", "voice_empty": "La nota de voz está vacía.",
        "voice_too_long": "La nota de voz es demasiado larga.",
        "voice_not_configured": "La transcripción no está configurada (falta GEMINI-API-KEY).",
        "voice_failed": "No pude transcribir la nota de voz. Inténtalo de nuevo.",
        "model_unavailable": "Modelo no disponible: {model}",
        "setup_busy": "Ya hay un paso de configuración en curso.",
        "restart_unavailable": "El reinicio no está disponible en este modo.",
        "restart_busy": "Espera a que termine la tarea en curso.",
        "attach_not_saved": "No pude registrar el adjunto.", "attach_invalid": "Ruta inválida: {path}",
        "attach_missing": "No existe: {path}",
        "attach_drive": "No puedo adjuntar una unidad completa ({path}); elige una carpeta.",
        "attach_damaged": "El archivo llegó dañado; vuelve a adjuntarlo.",
        "attach_too_big": "El archivo supera {mb} MB; adjúntalo desde su carpeta.",
        "attach_upload_failed": "No pude guardar el archivo adjunto.",
        "setup_install_first": "Primero instala Azure CLI.",
        "setup_login_timeout": "El inicio de sesión no terminó a tiempo; vuelve a intentarlo.",
        "setup_login_failed": "No se pudo iniciar sesión: {detail}", "setup_no_detail": "sin detalle",
        "setup_no_winget": "winget no está disponible en esta PC; descarga Azure CLI con el enlace.",
        "setup_install_failed": "La instalación de Azure CLI no terminó; descárgalo con el enlace.",
        "setup_not_installed": "Azure CLI no quedó instalado (¿se canceló el permiso de Windows?); vuelve a intentarlo o usa el enlace.",
    },
}
"""Every user-facing engine message, keyed by language then message id."""


def current_language() -> str:
    """Return the profile language when supported, else the default."""
    language = (get_settings().profile.language or "").strip().lower()[:2]
    return language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


def set_language(language: str) -> str:
    """Make `language` the profile language (window, engine messages, agent replies, voice) and return it.

    Raises:
        ValueError: the language is not supported.
        OSError: the user `.env` could not be written.
    """
    language = (language or "").strip().lower()
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError(f"unsupported language {language!r}")
    save_user_setting("AUTOPILOT_LANGUAGE", language)
    return language


def tr(key: str, **values: Any) -> str:
    """Return message `key` in the user's language, formatted with `values` (English, then the key, as fallbacks)."""
    template = MESSAGES[current_language()].get(key) or MESSAGES[DEFAULT_LANGUAGE].get(key)
    if template is None:
        logger.warning("Missing message %s", key)
        return key
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("Message %s could not be formatted: %s", key, exc)
        return template
