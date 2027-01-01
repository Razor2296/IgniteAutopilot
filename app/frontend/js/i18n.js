/* Ignite Autopilot window text in English and Spanish (same idea as Ignite Chat's translations.js).
 * The language comes from the engine profile (installer choice or the Personalizar toggle); the last one
 * is kept in localStorage so the window paints in the right language before the engine answers.
 * Static markup uses data-i18n / data-i18n-title / data-i18n-placeholder / data-i18n-aria attributes.
 */
(function () {
    'use strict';

    const LANG_KEY = 'autopilot.lang';
    const SUPPORTED = ['en', 'es'];

    const STRINGS = {
        en: {
            nav: 'Navigation', rail_tasks: 'Tasks', rail_activity: 'Activity', rail_connectors: 'MCP connectors',
            rail_monitors: 'Monitoring', rail_theme: 'Light/dark theme', rail_settings: 'Customize', rail_profile: 'Your profile',
            engine: 'Engine', search_tasks: 'Search tasks', new_task: 'New task', projects: 'Projects', add_folder: 'Add folder',
            recent: 'Recent', whole_pc: 'Whole computer', this_pc: 'This PC', project_chip: "This task's project",
            tools_chip_title: 'Connected MCP tools', tools_count: '{count} tools', online: 'online', task: 'Task',
            using_fallback_model: 'Using backup model: {model}',
            working: 'working…', typing: 'typing…', waiting_approval: 'waiting for your approval…', yesterday: 'Yesterday',
            call_title: 'Call Autopilot (voice conversation)', tts_title: 'Read replies aloud', stop: 'Stop', delete_task: 'Delete task',
            discard: 'Discard', send_voice: 'Send voice note', input_placeholder: 'Ask Autopilot anything',
            attach_title: 'Attach files or folders', attach_files: 'Files', attach_folder: 'Folder',
            attach_hint: 'You can also drag them here or paste them with Ctrl+V', drop_hint: 'Drop files or folders to attach them',
            approve_for_me: 'Approve for me', approve_for_me_title: 'Run destructive and external actions without asking',
            choose_model: 'Choose model', voice_note: 'Voice note', send: 'Send (Enter)',
            activity_title: 'Activity', activity_sub: 'Everything Autopilot did or saw. Each event is emailed to you.',
            connectors_title: 'MCP connectors', connectors_sub: 'Everything Autopilot can touch goes through an MCP server.',
            monitors_title: 'Monitoring', monitors_sub: 'Your computer, your folders and the files that go through Ignite API.',
            settings_title: 'Customize', settings_sub: 'How Autopilot looks and talks to you.',
            call_lock: 'End-to-end encrypted · your PC', calling: 'Calling…', mute_mic: 'Mute microphone', hang_up: 'Hang up',
            setup_title: 'Set up Autopilot on this PC',
            setup_sub: "Your model keys live in your Azure Key Vault. Autopilot reads them with Azure CLI and your session; they are never stored on the PC.",
            setup_account: 'Your Azure account', setup_keys: 'Model keys', setup_install: 'Install', setup_login: 'Sign in',
            setup_switch: 'Switch account', setup_download: 'Download Azure CLI', setup_later: 'Later', setup_recheck: 'Check again',
            setup_installing: 'Installing… Windows will ask for administrator permission.', setup_installed: 'Installed',
            setup_not_installed: 'Not installed on this PC.', setup_login_busy: 'Finish signing in in your browser…',
            setup_denied: '{account} has no access to Key Vault {vault}. Sign in with another account.',
            setup_login_hint: 'Sign in with the account that has access to the Key Vault.', setup_ready: 'Ready: {list}',
            setup_missing: 'The {provider} key is missing in {vault}.', setup_pending: 'Read from {vault} once you sign in.',
            setup_your_vault: 'your Key Vault', setup_restarting: 'Restarting Autopilot with your keys…', setup_checking: 'Checking…',
            setup_done: 'Done: Autopilot can now use your models', setup_reopen: 'Close and open Autopilot to finish the setup',
            bridge_missing: 'Desktop bridge not available',
            good_morning: 'Good morning', good_afternoon: 'Good afternoon', good_evening: 'Good evening',
            welcome_intro: "{greeting}{name} 👋 I'm Autopilot, your agent on this PC. Here's what I can do for you:",
            welcome_project_before: 'What shall we do in ', welcome_project_after: '?',
            welcome_ask: 'What shall we do today? Type, send me a voice note or pick an idea below.',
            folder: 'Folder', remove: 'Remove', max_attachments: 'Up to {count} attachments per message',
            too_big: '{name} is over {mb} MB; attach it from its folder', read_failed: "I couldn't read {name}",
            screenshot: 'screenshot', attach_default_text: 'Take a look at what I attached.',
            step_running: 'running', step_input: 'Input', step_result: 'Result', step_ok: 'done', step_error: 'error', step_denied: 'denied',
            yes: 'yes', no: 'no', approved: '✔ Approved', denied: '✖ Denied', tech_details: 'Technical details',
            deny: 'Deny', approve: 'Approve', use_tool: 'Use {tool} on {server}', using_server: 'Using {server}…',
            pending_reconciliations: 'Pending reconciliations', no_proposals: 'No reconciliations are waiting for your decision.',
            live_proposal: 'Payment reconciliation', test_proposal: 'Test reconciliation',
            proposal_matched: 'Proposed match', proposal_pending: 'Unpaid', proposal_review: 'Review',
            proposal_unregistered: 'Not in ERP', proposal_no_charge: 'No amount due', proposal_bank_charge: 'Bank charge',
            proposal_unidentified: 'Unidentified payment', proposal_unusable: 'Missing data',
            proposal_unchanged: 'No decision was recorded. This proposal is still pending.',
            first_vote: 'Approve first step', vote_reason: 'Enter a decision reason', first_voter: 'First approval',
            reject_proposal: 'Reject proposal', release_proposal: 'Approve and publish',
            play: 'Play', voice_gone: 'This voice note is no longer stored.',
            mic_failed: "I couldn't use the microphone. Check Windows microphone permissions.",
            listening: 'Listening…', thinking: 'Thinking…', speaking: 'Speaking…', mic_muted: 'Microphone muted',
            not_understood: "I couldn't understand the audio. Please try again.", code_block: '(code block)', link: 'link',
            tts_on: 'Read replies to your voice notes aloud (on)', tts_off: 'Read replies aloud (off)',
            return_to_task: 'Return to active task', reconnect_task: 'Check interrupted task',
            hide_history: 'Hide sidebar history and folders', history_unavailable: 'Task history is unavailable.',
            load_failed: 'Could not load this task. Your current conversation is unchanged.',
            unknown_outcome: 'Connection interrupted. Check the task before retrying.',
            stopping: 'Stop requested. An action already in progress may still finish.',
            stopped: 'Task stopped. Check completed actions before retrying.',
            confirm_delete: 'Delete this conversation and its saved history? This cannot be undone.',
            delete_failed: 'Could not delete the conversation.', offline: 'Engine offline',
            unavailable_activity: 'Activity is unavailable. Reopen this view to retry.',
            auto_warning: 'Automatic approval is on. External and destructive actions can run without asking.',
            no_activity: 'No activity yet.', emailed: '✉ sent', no_connectors: 'No connectors (is the engine off?).',
            connector_tools: '{transport} · {count} tools', disconnected: 'Disconnected: {error}', no_detail: 'no detail',
            disk: 'Disk {mount}', health_title: 'Computer health',
            watch_ignite: 'Ignite API', watch_ignite_sub: 'Every file processed by Ignite API is emailed to you.',
            watch_folders: 'Folders', watch_folders_sub: 'New or changed files.',
            watch_health: 'Health alerts', watch_health_sub: 'Full disk or RAM at its limit.',
            watch_mcp_sub: 'MCP connector watcher.', last_check: '{sub} Last check {time}.', starting: '{sub} Starting…',
            notice_email: 'To let Autopilot email you and read your Gmail, create an <b>app password</b> in your Google account and store it in Key Vault <code>kvigniteautopilot</code> as <code>AUTOPILOT-SMTP-PASSWORD</code>.',
            notice_memory: 'Neon memory is not ready yet (check <code>AUTOPILOT-DATABASE-URL</code>).',
            name: 'Name', notify_email: 'Notification email', language: 'Language', model: 'Model', your_photo: 'Your photo',
            change_photo: 'Change photo', bad_image: "I couldn't use that image.", accent: 'Accent color',
            tool_steps: 'Tool steps', show_in_chat: 'Show in chat', language_saved: 'Language changed to English',
            language_failed: "I couldn't change the language",
            settings_note: 'Name and email are changed in <code>%LOCALAPPDATA%\\IgniteAutopilot\\.env</code> (AUTOPILOT_USER_NAME, AUTOPILOT_USER_EMAIL).',
            engine_online: 'Engine {version} online',
        },
        es: {
            nav: 'Navegación', rail_tasks: 'Tareas', rail_activity: 'Actividad', rail_connectors: 'Conectores MCP',
            rail_monitors: 'Vigilancia', rail_theme: 'Tema claro/oscuro', rail_settings: 'Personalizar', rail_profile: 'Tu perfil',
            engine: 'Motor', search_tasks: 'Buscar tareas', new_task: 'Nueva tarea', projects: 'Proyectos', add_folder: 'Agregar carpeta',
            recent: 'Recientes', whole_pc: 'Todo el equipo', this_pc: 'Este equipo', project_chip: 'Proyecto de esta tarea',
            tools_chip_title: 'Herramientas MCP conectadas', tools_count: '{count} herramientas', online: 'en línea', task: 'Tarea',
            using_fallback_model: 'Usando modelo de respaldo: {model}',
            working: 'trabajando…', typing: 'escribiendo…', waiting_approval: 'esperando tu aprobación…', yesterday: 'Ayer',
            call_title: 'Llamar a Autopilot (conversación por voz)', tts_title: 'Leer respuestas en voz alta', stop: 'Detener', delete_task: 'Eliminar tarea',
            discard: 'Descartar', send_voice: 'Enviar nota de voz', input_placeholder: 'Pídele lo que sea a Autopilot',
            attach_title: 'Adjuntar archivos o carpetas', attach_files: 'Archivos', attach_folder: 'Carpeta',
            attach_hint: 'También puedes arrastrarlos aquí o pegarlos con Ctrl+V', drop_hint: 'Suelta archivos o carpetas para adjuntarlos',
            approve_for_me: 'Aprobar por mí', approve_for_me_title: 'Ejecutar acciones destructivas y externas sin preguntar',
            choose_model: 'Elegir modelo', voice_note: 'Nota de voz', send: 'Enviar (Enter)',
            activity_title: 'Actividad', activity_sub: 'Todo lo que Autopilot hizo o vio. Cada evento se envía a tu correo.',
            connectors_title: 'Conectores MCP', connectors_sub: 'Todo lo que Autopilot puede tocar pasa por un servidor MCP.',
            monitors_title: 'Vigilancia', monitors_sub: 'Tu equipo, tus carpetas y los archivos que pasan por Ignite API.',
            settings_title: 'Personalizar', settings_sub: 'Así se ve y así te habla Autopilot.',
            call_lock: 'Cifrado de extremo a extremo · tu PC', calling: 'Llamando…', mute_mic: 'Silenciar micrófono', hang_up: 'Colgar',
            setup_title: 'Configura Autopilot en esta PC',
            setup_sub: 'Las claves de tus modelos viven en tu Key Vault de Azure. Autopilot las lee con Azure CLI y tu sesión; nunca se guardan en la PC.',
            setup_account: 'Tu cuenta de Azure', setup_keys: 'Claves de los modelos', setup_install: 'Instalar', setup_login: 'Iniciar sesión',
            setup_switch: 'Cambiar cuenta', setup_download: 'Descargar Azure CLI', setup_later: 'Más tarde', setup_recheck: 'Revisar de nuevo',
            setup_installing: 'Instalando… Windows te pedirá permiso de administrador.', setup_installed: 'Instalado',
            setup_not_installed: 'No está instalado en esta PC.', setup_login_busy: 'Completa el inicio de sesión en tu navegador…',
            setup_denied: '{account} no tiene acceso al Key Vault {vault}. Inicia sesión con otra cuenta.',
            setup_login_hint: 'Inicia sesión con la cuenta que tiene acceso al Key Vault.', setup_ready: 'Listas: {list}',
            setup_missing: 'Falta la clave de {provider} en {vault}.', setup_pending: 'Se leen de {vault} cuando inicies sesión.',
            setup_your_vault: 'tu Key Vault', setup_restarting: 'Reiniciando Autopilot con tus claves…', setup_checking: 'Revisando…',
            setup_done: 'Listo: Autopilot ya tiene acceso a tus modelos', setup_reopen: 'Cierra y abre Autopilot para terminar la configuración',
            bridge_missing: 'Puente de escritorio no disponible',
            good_morning: 'Buenos días', good_afternoon: 'Buenas tardes', good_evening: 'Buenas noches',
            welcome_intro: '{greeting}{name} 👋 Soy Autopilot, tu agente en esta PC. Esto es lo que puedo hacer por ti:',
            welcome_project_before: '¿Qué hacemos en ', welcome_project_after: '?',
            welcome_ask: '¿Qué hacemos hoy? Escríbeme, mándame una nota de voz o elige una idea de abajo.',
            folder: 'Carpeta', remove: 'Quitar', max_attachments: 'Máximo {count} adjuntos por mensaje',
            too_big: '{name} supera {mb} MB; adjúntalo desde su carpeta', read_failed: 'No pude leer {name}',
            screenshot: 'captura', attach_default_text: 'Revisa lo que te adjunto.',
            step_running: 'en curso', step_input: 'Entrada', step_result: 'Resultado', step_ok: 'listo', step_error: 'error', step_denied: 'rechazado',
            yes: 'sí', no: 'no', approved: '✔ Aprobado', denied: '✖ Rechazado', tech_details: 'Detalles técnicos',
            deny: 'Rechazar', approve: 'Aprobar', use_tool: 'Usar {tool} en {server}', using_server: 'Usando {server}…',
            pending_reconciliations: 'Conciliaciones pendientes', no_proposals: 'No hay conciliaciones pendientes de tu decisión.',
            live_proposal: 'Conciliación de pagos', test_proposal: 'Conciliación de prueba',
            proposal_matched: 'Coincidencia propuesta', proposal_pending: 'Sin pago', proposal_review: 'Por revisar',
            proposal_unregistered: 'Fuera del ERP', proposal_no_charge: 'Sin importe a pagar', proposal_bank_charge: 'Comisión bancaria',
            proposal_unidentified: 'Pago sin identificar', proposal_unusable: 'Datos incompletos',
            proposal_unchanged: 'No se registró ninguna decisión. La propuesta sigue pendiente.',
            first_vote: 'Dar primera aprobación', vote_reason: 'Indica el motivo de la decisión', first_voter: 'Primera aprobación',
            reject_proposal: 'Rechazar propuesta', release_proposal: 'Aprobar y publicar',
            play: 'Reproducir', voice_gone: 'Esta nota de voz ya no está guardada.',
            mic_failed: 'No pude usar el micrófono. Revisa los permisos de micrófono de Windows.',
            listening: 'Escuchando…', thinking: 'Pensando…', speaking: 'Hablando…', mic_muted: 'Micrófono silenciado',
            not_understood: 'No se entendió el audio. Inténtalo de nuevo.', code_block: '(bloque de código)', link: 'enlace',
            tts_on: 'Leer en voz alta las respuestas a tus notas de voz (activado)', tts_off: 'Leer respuestas en voz alta (desactivado)',
            return_to_task: 'Volver a la tarea activa', reconnect_task: 'Consultar la tarea interrumpida',
            hide_history: 'Ocultar historial y carpetas de la barra lateral', history_unavailable: 'Historial no disponible.',
            load_failed: 'No se pudo cargar la tarea. Tu conversación actual sigue abierta.',
            unknown_outcome: 'Conexión interrumpida. Verifica la tarea antes de reintentar.',
            stopping: 'Se solicitó detener la tarea. Una acción en curso aún puede terminar.',
            stopped: 'Tarea detenida. Revisa las acciones completadas antes de reintentar.',
            confirm_delete: '¿Eliminar esta conversación y su historial? No se puede deshacer.',
            delete_failed: 'No se pudo eliminar la conversación.', offline: 'Motor sin conexión',
            unavailable_activity: 'Actividad no disponible. Vuelve a abrir esta vista para reintentar.',
            auto_warning: 'Aprobación automática activa. Las acciones externas y destructivas se pueden ejecutar sin preguntar.',
            no_activity: 'Todavía no hay actividad.', emailed: '✉ enviado', no_connectors: 'Sin conectores (¿motor apagado?).',
            connector_tools: '{transport} · {count} herramientas', disconnected: 'Desconectado: {error}', no_detail: 'sin detalle',
            disk: 'Disco {mount}', health_title: 'Salud del equipo',
            watch_ignite: 'Ignite API', watch_ignite_sub: 'Cada archivo procesado por Ignite API te llega por correo.',
            watch_folders: 'Carpetas', watch_folders_sub: 'Archivos nuevos o modificados.',
            watch_health: 'Alertas de salud', watch_health_sub: 'Disco lleno o RAM al límite.',
            watch_mcp_sub: 'Vigilante de un conector MCP.', last_check: '{sub} Última revisión {time}.', starting: '{sub} Iniciando…',
            notice_email: 'Para que Autopilot te escriba y lea tu Gmail, crea una <b>contraseña de aplicación</b> en tu cuenta de Google y guárdala en Key Vault <code>kvigniteautopilot</code> como <code>AUTOPILOT-SMTP-PASSWORD</code>.',
            notice_memory: 'La memoria en Neon aún no está lista (revisa <code>AUTOPILOT-DATABASE-URL</code>).',
            name: 'Nombre', notify_email: 'Correo de avisos', language: 'Idioma', model: 'Modelo', your_photo: 'Tu foto',
            change_photo: 'Cambiar foto', bad_image: 'No pude usar esa imagen.', accent: 'Color de acento',
            tool_steps: 'Pasos de herramientas', show_in_chat: 'Mostrar en el chat', language_saved: 'Idioma cambiado a español',
            language_failed: 'No pude cambiar el idioma',
            settings_note: 'Nombre y correo se cambian en <code>%LOCALAPPDATA%\\IgniteAutopilot\\.env</code> (AUTOPILOT_USER_NAME, AUTOPILOT_USER_EMAIL).',
            engine_online: 'Motor {version} en línea',
        },
    };

    // Lists and maps used by app.js (thinking phrases, approval cards, welcome bubble, suggestions).
    const DATA = {
        en: {
            phrasesStart: ['Reading your request…', 'Understanding what you need…', 'Analyzing the task…'],
            phrasesMiddle: ['Planning the steps…', 'Gathering context…', 'Weighing options…'],
            phrasesEnd: ['Preparing the answer…', 'Polishing details…', 'Almost done…'],
            phrasesByTopic: [
                [/code|c[oó]digo|project|proyecto|function|funci[oó]n|bug|test|python|script/i, ['Reviewing the code…', 'Searching the project…']],
                [/mail|correo|gmail|inbox|bandeja/i, ['Opening your email…', 'Reading your messages…']],
                [/spotify|music|m[uú]sica|song|canci[oó]n|playlist/i, ['Looking for music…', 'Checking your taste…']],
                [/disk|disco|ram|memory|memoria|cpu|computer|equipo|slow|lento|process|proceso/i, ['Checking your computer…', 'Measuring resources…']],
                [/folder|carpeta|file|archivo|downloads|descargas|documents|documentos|sort|ordena|clean|limpia/i, ['Exploring your folders…', 'Checking files…']],
                [/remember|recuerda|before|antes|last time/i, ['Searching your memory…']],
            ],
            serverPhrases: {
                workspace: 'Working on your files…', system: 'Checking your computer…', email: 'Checking your Gmail…',
                memory: 'Searching your memory…', spotify: 'Talking to Spotify (if a browser opened, authorize your account)…',
                apple_music: 'Talking to Apple Music (if a browser opened, authorize your account)…',
                steam: 'Checking Steam…', whatsapp: 'Opening WhatsApp…', zoom: 'Opening Zoom…',
                office: 'Working in Excel, Word or PowerPoint…', databases: 'Querying your databases…',
                documents: 'Processing documents with Ignite API…',
                payments: 'Running the payment flow in the cloud…',
            },
            actionLabels: {
                workspace__run_command: 'Run a command on your PC', workspace__delete_path: 'Delete a file or folder',
                system__kill_process: 'Close a program', email__send_email: 'Send an email',
                databases__execute: 'Change data in a database', steam__checkout: 'Open checkout for your Steam cart',
                steam__buy_game: 'Buy a game on Steam', steam__wishlist_remove: 'Remove games from your Steam wishlist',
                steam__open_store_page: 'Open a Steam store page', steam__open_store_pages: 'Open Steam store pages',
                spotify__remove_from_playlist: 'Remove songs from a Spotify playlist',
                apple_music__remove_from_playlist: 'Remove songs from an Apple Music playlist',
                whatsapp__open_chat: 'Open a WhatsApp chat', whatsapp__draft_message: 'Draft a WhatsApp message',
                zoom__join_meeting: 'Join a Zoom meeting', zoom__join_from_url: 'Join a Zoom meeting',
            },
            argLabels: {
                command: 'Command', cwd: 'In folder', path: 'File', target: 'Open', to: 'To', subject: 'Subject', body: 'Message',
                sql: 'Query', connection: 'Database', database: 'Database', appid: 'Game (appid)', appids: 'Games (appid)',
                phone: 'Phone', text: 'Text', meeting_id: 'Meeting', url: 'Link', pid: 'Process', playlist_id: 'Playlist',
                track_uris: 'Songs', track_ids: 'Songs', password: 'Password', display_name: 'Your name',
            },
            riskNotes: {
                destructive: 'may change or delete something that does not undo itself',
                external: 'leaves your PC: affects other people, services or money',
            },
            welcomeCapabilities: [
                ['workspace', 'Work on your files and your code'],
                ['office', 'Create and read Word, Excel, PowerPoint and PDF'],
                ['documents', 'Process invoices, reconcile payments and track contracts with Ignite API'],
                ['databases', 'Query your databases (SQL Server, Neon, SQLite)'],
                ['email', 'Check your Gmail and send you reports when you ask'],
                ['system', 'Check your computer and open your programs'],
                ['spotify', 'Build playlists and play music on Spotify'],
                ['steam', 'Look after your Steam wishlist and cart'],
                ['memory', 'Remember what we do together'],
            ],
            suggestions: [
                'How is my computer doing? Check disk, RAM and heavy processes',
                'Sort my Downloads folder by file type',
                'Check my Gmail inbox and summarize what matters',
                'Find TODOs in my project and propose how to solve them',
            ],
        },
        es: {
            phrasesStart: ['Leyendo tu pedido…', 'Entendiendo lo que necesitas…', 'Analizando la tarea…'],
            phrasesMiddle: ['Planificando los pasos…', 'Reuniendo contexto…', 'Revisando opciones…'],
            phrasesEnd: ['Preparando la respuesta…', 'Afinando detalles…', 'Casi listo…'],
            phrasesByTopic: [
                [/c[oó]digo|code|proyecto|project|funci[oó]n|function|bug|test|python|script/i, ['Revisando el código…', 'Buscando en el proyecto…']],
                [/correo|gmail|email|bandeja|mail/i, ['Abriendo tu correo…', 'Leyendo tus mensajes…']],
                [/spotify|m[uú]sica|music|canci[oó]n|song|playlist|lista/i, ['Buscando música…', 'Revisando tus gustos…']],
                [/disco|disk|ram|memoria|memory|cpu|equipo|lento|proceso/i, ['Revisando tu equipo…', 'Midiendo recursos…']],
                [/carpeta|folder|archivo|file|descargas|documentos|ordena|limpia/i, ['Explorando tus carpetas…', 'Revisando archivos…']],
                [/recuerda|record|anterior|antes|remember/i, ['Buscando en tu memoria…']],
            ],
            serverPhrases: {
                workspace: 'Trabajando en tus archivos…', system: 'Revisando tu equipo…', email: 'Consultando tu Gmail…',
                memory: 'Buscando en tu memoria…', spotify: 'Hablando con Spotify (si se abrió el navegador, autoriza tu cuenta)…',
                apple_music: 'Hablando con Apple Music (si se abrió el navegador, autoriza tu cuenta)…',
                steam: 'Consultando Steam…', whatsapp: 'Abriendo WhatsApp…', zoom: 'Abriendo Zoom…',
                office: 'Trabajando en Excel, Word o PowerPoint…', databases: 'Consultando tus bases de datos…',
                documents: 'Procesando documentos con Ignite API…',
                payments: 'Corriendo el flujo de pagos en la nube…',
            },
            actionLabels: {
                workspace__run_command: 'Ejecutar un comando en tu PC', workspace__delete_path: 'Eliminar un archivo o carpeta',
                system__kill_process: 'Cerrar un programa', email__send_email: 'Enviar un correo',
                databases__execute: 'Cambiar datos en una base de datos', steam__checkout: 'Abrir el pago de tu carrito de Steam',
                steam__buy_game: 'Comprar un juego en Steam', steam__wishlist_remove: 'Quitar juegos de tu wishlist de Steam',
                steam__open_store_page: 'Abrir una ficha de la tienda de Steam', steam__open_store_pages: 'Abrir fichas de la tienda de Steam',
                spotify__remove_from_playlist: 'Quitar canciones de una playlist de Spotify',
                apple_music__remove_from_playlist: 'Quitar canciones de una playlist de Apple Music',
                whatsapp__open_chat: 'Abrir un chat de WhatsApp', whatsapp__draft_message: 'Preparar un mensaje de WhatsApp',
                zoom__join_meeting: 'Unirte a una reunión de Zoom', zoom__join_from_url: 'Unirte a una reunión de Zoom',
            },
            argLabels: {
                command: 'Comando', cwd: 'En la carpeta', path: 'Archivo', target: 'Abrir', to: 'Para', subject: 'Asunto', body: 'Mensaje',
                sql: 'Consulta', connection: 'Base de datos', database: 'Base', appid: 'Juego (appid)', appids: 'Juegos (appid)',
                phone: 'Teléfono', text: 'Texto', meeting_id: 'Reunión', url: 'Enlace', pid: 'Proceso', playlist_id: 'Playlist',
                track_uris: 'Canciones', track_ids: 'Canciones', password: 'Contraseña', display_name: 'Tu nombre',
            },
            riskNotes: {
                destructive: 'puede cambiar o borrar algo que no se deshace solo',
                external: 'sale de tu PC: afecta a otras personas, servicios o dinero',
            },
            welcomeCapabilities: [
                ['workspace', 'Trabajar en tus archivos y tu código'],
                ['office', 'Crear y leer Word, Excel, PowerPoint y PDF'],
                ['documents', 'Procesar facturas, conciliar pagos y vigilar contratos con Ignite API'],
                ['databases', 'Consultar tus bases de datos (SQL Server, Neon, SQLite)'],
                ['email', 'Revisar tu Gmail y mandarte reportes cuando los pidas'],
                ['system', 'Revisar tu equipo y abrir tus programas'],
                ['spotify', 'Armar playlists y poner música en Spotify'],
                ['steam', 'Cuidar tu wishlist y tu carrito de Steam'],
                ['memory', 'Recordar lo que hacemos juntos'],
            ],
            suggestions: [
                '¿Cómo está mi equipo? Revisa disco, RAM y procesos pesados',
                'Ordena mi carpeta Descargas por tipo de archivo',
                'Revisa mi bandeja de Gmail y resúmeme lo importante',
                'Busca TODOs en mi proyecto y propón cómo resolverlos',
            ],
        },
    };

    function initialLang() {
        const saved = localStorage.getItem(LANG_KEY);
        if (SUPPORTED.includes(saved)) return saved;
        return String(navigator.language || 'en').toLowerCase().startsWith('es') ? 'es' : 'en';
    }

    let lang = initialLang();

    function t(key, vars) {
        const text = (STRINGS[lang] && STRINGS[lang][key]) ?? STRINGS.en[key] ?? key;
        return vars ? text.replace(/\{(\w+)\}/g, (match, name) => (name in vars ? String(vars[name]) : match)) : text;
    }

    function data(name) {
        return (DATA[lang] && DATA[lang][name]) || DATA.en[name];
    }

    function applyI18n(root) {
        const scope = root || document;
        scope.querySelectorAll('[data-i18n]').forEach((node) => { node.textContent = t(node.dataset.i18n); });
        scope.querySelectorAll('[data-i18n-title]').forEach((node) => { node.title = t(node.dataset.i18nTitle); });
        scope.querySelectorAll('[data-i18n-placeholder]').forEach((node) => { node.placeholder = t(node.dataset.i18nPlaceholder); });
        scope.querySelectorAll('[data-i18n-aria]').forEach((node) => { node.setAttribute('aria-label', t(node.dataset.i18nAria)); });
        document.documentElement.lang = lang;
    }

    function setLang(next) {
        if (!SUPPORTED.includes(next) || next === lang) return false;
        lang = next;
        localStorage.setItem(LANG_KEY, next);
        applyI18n();
        return true;
    }

    window.i18n = { t, data, applyI18n, setLang, SUPPORTED, STRINGS, get lang() { return lang; } };
    window.t = t;
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => applyI18n());
    else applyI18n();
})();
