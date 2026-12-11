(() => {
    'use strict';

    const appEl = document.getElementById('chat-app');
    if (!appEl) return;

    const conversationId = parseInt(appEl.dataset.conversationId, 10);
    const userId = parseInt(appEl.dataset.userId, 10);
    const esMismaSede = appEl.dataset.esMismaSede === 'true';
    const esAuditoriaAdmin = appEl.dataset.esAuditoriaAdmin === 'true';
    const sedeCenterLat = parseFloat(appEl.dataset.sedeLat) || -35.4357;
    const sedeCenterLng = parseFloat(appEl.dataset.sedeLng) || -71.6212;
    const sedeRadioMetros = parseInt(appEl.dataset.sedeRadio, 10) || 150;
    const loginUrl = appEl.dataset.loginUrl || '/accounts/login/';

    const TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS = 600; // 10 minutos (sincronizado con views.py)
    const MAX_LONGITUD_MENSAJE_CHAT = 2000;
    const PREFIJOS_RESERVADOS = ['🚶', '📍', '🛡️', '✅', '⌛', '📦', '🚚', '⚠️', '🚫', '❌', '🤝', '💳', '🔒'];
    const storageNoticeKey = `rexmarket_chat_notice_seen_${conversationId}`;

    const messageList = document.getElementById('message-list');
    const messageInput = document.getElementById('message-input');

    let activePedido = null;
    let timerInasistenciaInterval = null;
    let timerExpiracionInterval = null;
    let modalValoracionAbierto = false;
    let mapaSede = null;
    let marcadorEncuentro = null;
    let html5QrScanner = null;
    let qrValidacionEnCurso = false;
    let envioMensajeEnCurso = false;
    let chatSocket = null;
    let reconnectAttempts = 0;
    let reconnectTimer = null;
    let usuarioSuspendido = false;

    function manejarSuspension(mensaje) {
        if (usuarioSuspendido) return;
        usuarioSuspendido = true;
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        if (chatSocket) {
            try {
                chatSocket.close();
            } catch (_) {}
        }
        alert(mensaje || 'Tu cuenta ha sido suspendida por incumplir las normas de la comunidad.');
        window.location.href = loginUrl;
    }

    function getCsrfToken() {
        const inputToken = document.querySelector('[name=csrfmiddlewaretoken]');
        if (inputToken && inputToken.value) return inputToken.value;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    async function postJsonSafe(url, payload = null) {
        const options = {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken(),
                'X-Requested-With': 'XMLHttpRequest'
            }
        };
        if (payload !== null) {
            options.body = JSON.stringify(payload);
        }

        const response = await fetch(url, options);
        const contentType = response.headers.get('content-type') || '';
        if (!contentType.includes('application/json')) {
            throw new Error(`Error del servidor (${response.status}).`);
        }

        const data = await response.json();
        if (data && data.banned) {
            manejarSuspension(data.message || data.error);
            const errBan = new Error(data.error || data.message || 'Cuenta suspendida.');
            errBan.banned = true;
            throw errBan;
        }

        if (!response.ok) {
            throw new Error(data.error || data.message || `Error HTTP ${response.status}`);
        }
        return data;
    }

    // =========================================================================
    // GEOLOCALIZACIÓN GPS (Requerida en 'en_sitio' y 'validar-qr')
    // =========================================================================
    function obtenerUbicacionGPS() {
        return new Promise((resolve, reject) => {
            if (!('geolocation' in navigator)) {
                reject(new Error('Tu navegador no soporta geolocalización GPS, necesaria para validar presencia en sede.'));
                return;
            }
            navigator.geolocation.getCurrentPosition(
                (position) => {
                    resolve({
                        latitud: position.coords.latitude,
                        longitud: position.coords.longitude
                    });
                },
                (err) => {
                    if (err.code === err.PERMISSION_DENIED) {
                        reject(new Error('Debes permitir el acceso a tu ubicación GPS en el navegador para confirmar tu presencia en el punto de encuentro.'));
                    } else if (err.code === err.TIMEOUT) {
                        reject(new Error('No se pudo obtener tu ubicación GPS a tiempo. Verifica que tengas la ubicación activada e intenta nuevamente.'));
                    } else {
                        reject(new Error('No se pudo determinar tu ubicación GPS actual. Activa la ubicación del dispositivo e intenta de nuevo.'));
                    }
                },
                {
                    enableHighAccuracy: true,
                    timeout: 12000,
                    maximumAge: 5000
                }
            );
        });
    }

    // =========================================================================
    // AVISO DE PRIVACIDAD Y MODERACIÓN AL INICIAR CHAT
    // =========================================================================
    function inicializarAvisoSeguridadChat() {
        if (esAuditoriaAdmin) return;
        const bannerFull = document.getElementById('chat-security-banner-full');
        const bannerMini = document.getElementById('chat-security-banner-mini');
        if (!bannerFull || !bannerMini) return;

        const yaVisto = localStorage.getItem(storageNoticeKey) === 'true';
        if (yaVisto) {
            bannerFull.style.display = 'none';
            bannerMini.style.display = 'flex';
        } else {
            bannerFull.style.display = 'block';
            bannerMini.style.display = 'none';
        }
    }

    function aceptarAvisoSeguridadChat() {
        localStorage.setItem(storageNoticeKey, 'true');
        const bannerFull = document.getElementById('chat-security-banner-full');
        const bannerMini = document.getElementById('chat-security-banner-mini');
        if (bannerFull) bannerFull.style.display = 'none';
        if (bannerMini) bannerMini.style.display = 'flex';
    }

    function mostrarAvisoSeguridadCompleto() {
        const bannerFull = document.getElementById('chat-security-banner-full');
        const bannerMini = document.getElementById('chat-security-banner-mini');
        if (bannerFull) bannerFull.style.display = 'block';
        if (bannerMini) bannerMini.style.display = 'none';
    }

    // =========================================================================
    // MAPA INTERACTIVO Y CÁLCULO HAVERSINE
    // =========================================================================
    function calcularDistanciaJS(lat1, lon1, lat2, lon2) {
        const R = 6371000;
        const dLat = (lat2 - lat1) * Math.PI / 180;
        const dLon = (lon2 - lon1) * Math.PI / 180;
        const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
                  Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
                  Math.sin(dLon / 2) * Math.sin(dLon / 2);
        return R * (2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a)));
    }

    function actualizarCoordenadaSeleccionada(lat, lng) {
        const latInput = document.getElementById('entrega-lat');
        const lngInput = document.getElementById('entrega-lng');
        const badgeDist = document.getElementById('badge-distancia-sede');
        const btnConfirmar = document.getElementById('btn-confirmar-propuesta');
        if (!latInput || !lngInput || !badgeDist || !btnConfirmar) return;

        latInput.value = lat.toFixed(6);
        lngInput.value = lng.toFixed(6);

        const dist = Math.round(calcularDistanciaJS(sedeCenterLat, sedeCenterLng, lat, lng));
        if (dist <= sedeRadioMetros) {
            badgeDist.className = 'badge bg-success';
            badgeDist.textContent = `Dentro del campus (${dist} m)`;
            btnConfirmar.disabled = false;
        } else {
            badgeDist.className = 'badge bg-danger';
            badgeDist.textContent = `Fuera de perímetro (${dist} m > ${sedeRadioMetros} m)`;
            btnConfirmar.disabled = true;
        }
    }

    function inicializarMapaSede() {
        const mapEl = document.getElementById('mapa-sede-interactivo');
        if (!mapEl || typeof L === 'undefined') return;

        if (!mapaSede) {
            const osmLayer = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
                maxZoom: 19,
                attribution: '&copy; OpenStreetMap'
            });
            const googleHybrid = L.tileLayer('https://{s}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}', {
                maxZoom: 20,
                subdomains: ['mt0', 'mt1', 'mt2', 'mt3'],
                attribution: 'Google Satélite'
            });

            mapaSede = L.map('mapa-sede-interactivo', {
                center: [sedeCenterLat, sedeCenterLng],
                zoom: 17,
                layers: [googleHybrid]
            });

            L.control.layers({ 'Satélite': googleHybrid, 'Mapa Calles': osmLayer }).addTo(mapaSede);

            L.circle([sedeCenterLat, sedeCenterLng], {
                color: '#0d6efd',
                fillColor: '#0d6efd',
                fillOpacity: 0.12,
                radius: sedeRadioMetros
            }).addTo(mapaSede);

            marcadorEncuentro = L.marker([sedeCenterLat, sedeCenterLng], { draggable: true }).addTo(mapaSede);
            marcadorEncuentro.bindPopup('<b>Punto de encuentro</b><br>Arrástrame al lugar exacto').openPopup();

            marcadorEncuentro.on('dragend', (e) => {
                const pos = e.target.getLatLng();
                actualizarCoordenadaSeleccionada(pos.lat, pos.lng);
            });

            mapaSede.on('click', (e) => {
                marcadorEncuentro.setLatLng(e.latlng);
                actualizarCoordenadaSeleccionada(e.latlng.lat, e.latlng.lng);
            });
        }

        setTimeout(() => {
            mapaSede.invalidateSize();
            actualizarCoordenadaSeleccionada(sedeCenterLat, sedeCenterLng);
        }, 250);
    }

    function openPactarEntregaModal() {
        const modalEl = document.getElementById('pactarEntregaModal');
        if (!modalEl) return;
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
        if (esMismaSede) {
            inicializarMapaSede();
        }
    }

    function notificarActualizacionSocket() {
        if (!esAuditoriaAdmin && chatSocket && chatSocket.readyState === WebSocket.OPEN) {
            chatSocket.send(JSON.stringify({ action: 'actualizar_chat' }));
        }
    }

    // =========================================================================
    // ACCIONES DE TRACKING Y ENTREGA
    // =========================================================================
    function guardarPuntoEntrega(btn) {
        let payload = {};

        if (esMismaSede) {
            const lugarNombre = document.getElementById('entrega-lugar-nombre').value.trim();
            const lat = document.getElementById('entrega-lat').value;
            const lng = document.getElementById('entrega-lng').value;

            if (lugarNombre.length < 3) {
                alert('Escribe una referencia exacta de al menos 3 caracteres dentro de la sede (ej: Cafetería central).');
                return;
            }
            payload = {
                tipo_entrega: 'presencial',
                lugar_nombre: lugarNombre,
                latitud: lat,
                longitud: lng
            };
        } else {
            const empresaEnvio = document.getElementById('select-empresa-envio').value;
            const direccionEnvio = document.getElementById('input-direccion-envio').value.trim();

            if (direccionEnvio.length < 6) {
                alert('Indica una sucursal o dirección de destino completa (mínimo 6 caracteres).');
                return;
            }
            payload = {
                tipo_entrega: 'envio',
                empresa_envio: empresaEnvio,
                direccion_envio: direccionEnvio
            };
        }

        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/tracking/proponer/`, payload)
            .then((data) => {
                const modalEl = document.getElementById('pactarEntregaModal');
                if (modalEl) bootstrap.Modal.getOrCreateInstance(modalEl).hide();

                actualizarUIBannerTracking(data.pedido);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al proponer entrega.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    function responderSolicitud(aceptar, btn) {
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/tracking/responder/`, { aceptar: Boolean(aceptar) })
            .then((data) => {
                actualizarUIBannerTracking(data.pedido);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) {
                    alert(err.message || 'Error al responder solicitud.');
                    loadMessages();
                }
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    function cancelarPedidoAcordado(btn) {
        if (!confirm('¿Seguro que deseas cancelar esta coordinación de entrega? La reserva se liberará inmediatamente.')) {
            return;
        }
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/pedido/cancelar/`)
            .then((data) => {
                if (data.pedido && data.pedido.id) {
                    localStorage.removeItem(`pedido_en_camino_${data.pedido.id}_${userId}`);
                }
                actualizarUIBannerTracking(data.pedido, false, false);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) {
                    alert(err.message || 'No se pudo cancelar la coordinación.');
                    loadMessages();
                }
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    function actualizarUIBannerTracking(pedido, prodReservado = false, prodVendido = false) {
        const btnPactar = document.getElementById('btn-pactar-entrega');

        if (!pedido) {
            if (btnPactar) {
                if (prodVendido) {
                    btnPactar.disabled = true;
                    btnPactar.className = 'btn btn-danger btn-sm fw-bold';
                    btnPactar.innerHTML = '<i class="bi bi-bag-check-fill me-1"></i>Vendido';
                } else if (prodReservado) {
                    btnPactar.disabled = true;
                    btnPactar.className = 'btn btn-warning btn-sm text-dark fw-bold';
                    btnPactar.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>Reservado';
                } else {
                    btnPactar.disabled = false;
                    btnPactar.className = 'btn btn-light btn-sm text-primary fw-bold shadow-sm btn-tracking-header';
                    btnPactar.innerHTML = esMismaSede
                        ? '<i class="bi bi-geo-alt-fill me-1 text-danger"></i>Pactar Entrega'
                        : '<i class="bi bi-truck me-1 text-primary"></i>Coordinar Envío';
                }
            }
            return;
        }

        activePedido = pedido;

        // Si el pedido dejó de estar en 'en_sitio' (por cierre o cancelación remota), cerrar modal QR
        if (pedido.estado !== 'en_sitio') {
            const qrModalEl = document.getElementById('qrModal');
            if (qrModalEl && qrModalEl.classList.contains('show')) {
                detenerEscanerQR();
                bootstrap.Modal.getOrCreateInstance(qrModalEl).hide();
            }
        }

        const banner = document.getElementById('tracking-banner');
        const actionsContainer = document.getElementById('tracking-actions');
        const stepperPresencial = document.getElementById('stepper-presencial');
        const stepperEnvio = document.getElementById('stepper-envio');

        if (banner) banner.style.display = 'block';
        if (!actionsContainer) return;

        actionsContainer.innerHTML = '';
        if (timerInasistenciaInterval) clearInterval(timerInasistenciaInterval);
        if (timerExpiracionInterval) clearInterval(timerExpiracionInterval);

        const esEnvio = pedido.tipo_entrega === 'envio';
        if (stepperPresencial) stepperPresencial.style.display = esEnvio ? 'none' : 'flex';
        if (stepperEnvio) stepperEnvio.style.display = esEnvio ? 'flex' : 'none';

        if (btnPactar) {
            if (pedido.estado === 'completado' || prodVendido) {
                btnPactar.disabled = true;
                btnPactar.className = 'btn btn-success btn-sm fw-bold';
                btnPactar.innerHTML = '<i class="bi bi-check-circle-fill me-1"></i>Finalizada';
            } else if (pedido.estado === 'cancelado_inasistencia') {
                btnPactar.disabled = false;
                btnPactar.className = 'btn btn-light btn-sm text-primary fw-bold shadow-sm btn-tracking-header';
                btnPactar.innerHTML = esMismaSede
                    ? '<i class="bi bi-geo-alt-fill me-1 text-danger"></i>Nueva Entrega'
                    : '<i class="bi bi-truck me-1 text-primary"></i>Nuevo Envío';
            } else if (pedido.estado === 'rechazado' || pedido.estado === 'expirado' || pedido.estado === 'cancelado_admin') {
                if (prodReservado) {
                    btnPactar.disabled = true;
                    btnPactar.className = 'btn btn-warning btn-sm text-dark fw-bold';
                    btnPactar.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>Reservado';
                } else {
                    btnPactar.disabled = false;
                    btnPactar.className = 'btn btn-light btn-sm text-primary fw-bold shadow-sm btn-tracking-header';
                    btnPactar.innerHTML = esMismaSede
                        ? '<i class="bi bi-geo-alt-fill me-1 text-danger"></i>Pactar Entrega'
                        : '<i class="bi bi-truck me-1 text-primary"></i>Coordinar Envío';
                }
            } else {
                btnPactar.disabled = true;
            }
        }

        // COMPLETADO
        if (pedido.estado === 'completado') {
            document.getElementById('badge-lugar').textContent = esEnvio
                ? `Encomienda: ${pedido.empresa_envio} (${pedido.codigo_seguimiento || 'Entregado'})`
                : `Punto: ${pedido.lugar_nombre}`;
            document.getElementById('badge-estado-texto').textContent = 'Estado: Transacción Completada';

            if (esEnvio) {
                document.getElementById('step-envio-acordado').className = 'stepper-item completed';
                document.getElementById('step-envio-enviado').className = 'stepper-item completed';
                document.getElementById('step-envio-completado').className = 'stepper-item completed';
            } else {
                ['acordado', 'en_camino', 'en_sitio', 'completado'].forEach((st) => {
                    const el = document.getElementById(`step-${st}`);
                    if (el) el.className = 'stepper-item completed';
                });
            }

            let htmlCompletado = '<span class="badge bg-success p-2 fs-6"><i class="bi bi-patch-check-fill me-1"></i>Transacción Exitosa</span>';
            if (!esAuditoriaAdmin && userId === pedido.comprador_id && !pedido.ya_valorado) {
                htmlCompletado += `
                    <button type="button" class="btn btn-sm btn-outline-warning text-dark fw-bold" data-action="abrir-valoracion">
                        <i class="bi bi-star-fill text-warning me-1"></i>Calificar
                    </button>`;
            }
            actionsContainer.innerHTML = htmlCompletado;

            const yaOmitido = localStorage.getItem(`rating_dismissed_${pedido.id}`) === 'true';
            if (!esAuditoriaAdmin && userId === pedido.comprador_id && !pedido.ya_valorado && !yaOmitido && !modalValoracionAbierto) {
                modalValoracionAbierto = true;
                setTimeout(abrirModalValoracion, 400);
            }
            return;
        }

        // CANCELADO POR INASISTENCIA
        if (pedido.estado === 'cancelado_inasistencia') {
            document.getElementById('badge-lugar').textContent = `Punto: ${pedido.lugar_nombre}`;
            document.getElementById('badge-estado-texto').textContent = 'Estado: Cancelada por Inasistencia';
            const textoBadge = (userId === pedido.comprador_id)
                ? '<i class="bi bi-x-circle-fill me-1"></i>Transacción Fallida (1★ asignada)'
                : '<i class="bi bi-x-circle-fill me-1"></i>Transacción Cancelada por Inasistencia';
            actionsContainer.innerHTML = `<span class="badge bg-danger p-2 fs-6">${textoBadge}</span>`;
            return;
        }

        // CANCELADO / ANULADO
        if (pedido.estado === 'cancelado_admin') {
            document.getElementById('badge-lugar').textContent = `Punto: ${pedido.lugar_nombre}`;
            document.getElementById('badge-estado-texto').textContent = 'Estado: Cancelada';
            actionsContainer.innerHTML = '<span class="badge bg-secondary p-2 fs-6"><i class="bi bi-slash-circle me-1"></i>Coordinación Cancelada</span>';
            return;
        }

        // EXPIRADO TRAS 1 HORA SIN RESPUESTA
        if (pedido.estado === 'expirado') {
            document.getElementById('badge-lugar').textContent = `Propuesta anterior: ${pedido.lugar_nombre}`;
            document.getElementById('badge-estado-texto').textContent = 'Estado: Expirado (1h sin respuesta)';
            actionsContainer.innerHTML = '<span class="badge bg-warning text-dark p-2"><i class="bi bi-clock-history me-1"></i>Propuesta Expirada por Inactividad (1h)</span>';
            return;
        }

        // RECHAZADO
        if (pedido.estado === 'rechazado') {
            document.getElementById('badge-estado-texto').textContent = 'Estado: Rechazada';
            actionsContainer.innerHTML = '<span class="badge bg-secondary p-2 fs-6">Propuesta Rechazada</span>';
            return;
        }

        // SOLICITADO / PROPUESTO (CUENTA REGRESIVA DE 1 HORA)
        if (pedido.estado === 'solicitado' || pedido.estado === 'propuesto') {
            document.getElementById('badge-lugar').textContent = esEnvio
                ? `Envío Propuesto: ${pedido.empresa_envio} → ${pedido.direccion_envio}`
                : `Punto Propuesto: ${pedido.lugar_nombre}`;
            document.getElementById('badge-estado-texto').textContent = 'Estado: Esperando Confirmación';

            let segsExp = pedido.segundos_restantes_expiracion || 0;
            const expSpan = document.createElement('span');
            expSpan.className = 'badge bg-warning text-dark font-monospace';

            const actualizarRelojExpiracion = () => {
                if (segsExp <= 0) {
                    clearInterval(timerExpiracionInterval);
                    expSpan.textContent = 'Expirando...';
                    if (!esAuditoriaAdmin) {
                        postJsonSafe(`/conversations/${conversationId}/tracking/verificar-expiracion/`)
                            .finally(() => loadMessages());
                    }
                    return;
                }
                const mins = Math.floor(segsExp / 60);
                const secs = segsExp % 60;
                expSpan.innerHTML = `<i class="bi bi-hourglass-split me-1"></i>Expira en ${mins}:${secs < 10 ? '0' : ''}${secs}`;
                segsExp--;
            };

            actualizarRelojExpiracion();
            timerExpiracionInterval = setInterval(actualizarRelojExpiracion, 1000);
            actionsContainer.appendChild(expSpan);

            if (!esAuditoriaAdmin && pedido.propuesto_por_id !== userId) {
                actionsContainer.insertAdjacentHTML('beforeend', `
                    <span class="me-1 fw-bold text-dark small">¿Aceptas?</span>
                    <button type="button" class="btn btn-sm btn-success fw-bold" data-action="aceptar-solicitud">Aceptar y Reservar</button>
                    <button type="button" class="btn btn-sm btn-outline-danger fw-bold" data-action="rechazar-solicitud">Rechazar</button>`);
            } else if (!esAuditoriaAdmin) {
                actionsContainer.insertAdjacentHTML('beforeend', `
                    <span class="text-muted fst-italic small">Esperando confirmación...</span>
                    <button type="button" class="btn btn-sm btn-outline-danger fw-semibold" data-action="cancelar-pedido">
                        <i class="bi bi-x-lg me-1"></i>Cancelar propuesta
                    </button>`);
            }
            return;
        }

        // FLUJO DE ENVÍO INTERREGIONAL ACTIVO
        if (esEnvio) {
            document.getElementById('badge-lugar').textContent = `${pedido.empresa_envio} → ${pedido.direccion_envio}`;
            document.getElementById('badge-estado-texto').textContent = `Estado: ${pedido.estado_display} (Reservado)`;

            const stAcordado = document.getElementById('step-envio-acordado');
            const stEnviado = document.getElementById('step-envio-enviado');
            const stComp = document.getElementById('step-envio-completado');

            stAcordado.className = 'stepper-item ' + (pedido.estado === 'acordado' ? 'active' : 'completed');
            stEnviado.className = 'stepper-item ' + (pedido.estado === 'enviado' ? 'active' : (pedido.estado === 'completado' ? 'completed' : ''));
            stComp.className = 'stepper-item';

            if (pedido.estado === 'acordado') {
                if (userId === pedido.vendedor_id) {
                    actionsContainer.innerHTML = `
                        <button type="button" class="btn btn-sm btn-primary fw-bold" data-action="abrir-despacho">
                            <i class="bi bi-upc-scan me-1"></i>Ingresar Código de Seguimiento
                        </button>`;
                } else {
                    actionsContainer.innerHTML = '<span class="text-muted small fst-italic">Artículo reservado para ti. Esperando despacho del vendedor...</span>';
                }
                if (!esAuditoriaAdmin) {
                    actionsContainer.innerHTML += `
                        <button type="button" class="btn btn-sm btn-outline-danger fw-semibold" data-action="cancelar-pedido">
                            <i class="bi bi-x-circle me-1"></i>Cancelar coordinación
                        </button>`;
                }
            } else if (pedido.estado === 'enviado') {
                actionsContainer.innerHTML = `
                    <span class="badge bg-info text-dark py-2 px-3">
                        <i class="bi bi-box-seam me-1"></i>Seguimiento: <strong>${escapeHtml(pedido.codigo_seguimiento)}</strong>
                    </span>`;
                if (userId === pedido.comprador_id) {
                    actionsContainer.innerHTML += `
                        <button type="button" class="btn btn-sm btn-success fw-bold" data-action="confirmar-recepcion">
                            <i class="bi bi-check2-circle me-1"></i>Confirmar Recepción
                        </button>`;
                }
            }
            return;
        }

        // FLUJO PRESENCIAL ACTIVO EN SEDE (SOLO QR + GPS)
        const latSafe = encodeURIComponent(pedido.latitud || '');
        const lngSafe = encodeURIComponent(pedido.longitud || '');
        document.getElementById('badge-lugar').innerHTML = `
            Punto: ${escapeHtml(pedido.lugar_nombre)}
            ${pedido.latitud && pedido.longitud ? `<a href="https://www.google.com/maps?q=${latSafe},${lngSafe}" target="_blank" rel="noopener noreferrer" class="text-white ms-2 text-decoration-underline"><i class="bi bi-box-arrow-up-right"></i> Maps</a>` : ''}
        `;
        document.getElementById('badge-estado-texto').textContent = `Estado: ${pedido.estado_display} • Reservado`;

        const esComprador = (userId === pedido.comprador_id);
        const yoEnSitio = esComprador ? Boolean(pedido.comprador_en_sitio) : Boolean(pedido.vendedor_en_sitio);
        const otroEnSitio = esComprador ? Boolean(pedido.vendedor_en_sitio) : Boolean(pedido.comprador_en_sitio);
        const yoEnCamino = yoEnSitio || (localStorage.getItem(`pedido_en_camino_${pedido.id}_${userId}`) === 'true');

        const estadosOrden = ['acordado', 'en_camino', 'en_sitio', 'completado'];
        const currentIdx = estadosOrden.indexOf(pedido.estado);
        estadosOrden.forEach((st, idx) => {
            const el = document.getElementById(`step-${st}`);
            if (el) {
                el.className = 'stepper-item';
                if (idx < currentIdx) el.classList.add('completed');
                if (idx === currentIdx) el.classList.add('active');
            }
        });

        // Secuencia obligatoria en views.py:
        // 1) "Voy en camino" -> 2) "Llegué al punto" (GPS <= radio sede) -> 3) QR cuando AMBOS están en sitio
        if (!yoEnCamino) {
            actionsContainer.innerHTML += `
                <button type="button" class="btn btn-sm btn-outline-primary fw-semibold" data-action="estado-en-camino">
                    <i class="bi bi-person-walking me-1"></i>Voy en camino
                </button>`;
        } else if (!yoEnSitio) {
            actionsContainer.innerHTML += `
                <button type="button" class="btn btn-sm btn-warning text-dark fw-semibold" data-action="estado-en-sitio">
                    <i class="bi bi-geo-fill me-1"></i>Llegué al punto
                </button>`;
        } else if (yoEnSitio && !otroEnSitio) {
            actionsContainer.innerHTML += `
                <span class="badge bg-primary-subtle text-primary border border-primary-subtle py-2 px-3">
                    <i class="bi bi-geo-alt-fill me-1"></i>Ya confirmaste llegada. Esperando a la contraparte...
                </span>`;
        } else if (yoEnSitio && otroEnSitio) {
            if (esComprador) {
                actionsContainer.innerHTML += `
                    <button type="button" class="btn btn-sm btn-success fw-bold" data-action="qr-comprador">
                        <i class="bi bi-qr-code me-1"></i>Mostrar mi QR
                    </button>`;
            } else {
                actionsContainer.innerHTML += `
                    <button type="button" class="btn btn-sm btn-success fw-bold" data-action="qr-vendedor">
                        <i class="bi bi-qr-code-scan me-1"></i>Escanear QR del Comprador
                    </button>`;
            }
        }

        if (!esAuditoriaAdmin && (pedido.estado === 'acordado' || pedido.estado === 'en_camino')) {
            actionsContainer.innerHTML += `
                <button type="button" class="btn btn-sm btn-outline-danger fw-semibold" data-action="cancelar-pedido">
                    <i class="bi bi-x-circle me-1"></i>Cancelar coordinación
                </button>`;
        }

        // Temporizador de tolerancia (10 minutos = 600s) para quien llegó primero
        if (pedido.estado === 'en_sitio' && pedido.quien_llego_primero_id === userId && !otroEnSitio) {
            let tiempoRestante = TIEMPO_ESPERA_INASISTENCIA_SEGUNDOS - (pedido.segundos_esperados || 0);
            const generarBotonInasistencia = () => {
                if (esComprador) {
                    return '<button type="button" class="btn btn-sm btn-danger fw-bold" data-action="reportar-inasistencia"><i class="bi bi-exclamation-triangle-fill me-1"></i>Reportar Inasistencia (1★)</button>';
                }
                return '<button type="button" class="btn btn-sm btn-outline-danger fw-bold" data-action="reportar-inasistencia"><i class="bi bi-x-circle-fill me-1"></i>Cancelar y Liberar</button>';
            };

            if (tiempoRestante <= 0) {
                actionsContainer.insertAdjacentHTML('beforeend', generarBotonInasistencia());
            } else {
                const timerSpan = document.createElement('span');
                timerSpan.id = 'timer-inasistencia-text';
                timerSpan.className = 'badge bg-dark font-monospace';
                actionsContainer.appendChild(timerSpan);

                const actualizarTimer = () => {
                    if (tiempoRestante <= 0) {
                        clearInterval(timerInasistenciaInterval);
                        timerSpan.outerHTML = generarBotonInasistencia();
                    } else {
                        const minutos = Math.floor(tiempoRestante / 60);
                        const segundos = tiempoRestante % 60;
                        timerSpan.textContent = `Tolerancia: ${minutos}:${segundos < 10 ? '0' : ''}${segundos}`;
                        tiempoRestante--;
                    }
                };
                actualizarTimer();
                timerInasistenciaInterval = setInterval(actualizarTimer, 1000);
            }
        }
    }

    function abrirModalDespacho() {
        const modalEl = document.getElementById('despachoEnvioModal');
        if (modalEl) bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }

    function enviarCodigoSeguimiento(btn) {
        const codigo = document.getElementById('input-codigo-seguimiento').value.trim();
        if (codigo.length < 4) {
            alert('Ingresa un código de seguimiento válido (mínimo 4 caracteres).');
            return;
        }
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/tracking/despachar/`, { codigo_seguimiento: codigo })
            .then((data) => {
                const modalEl = document.getElementById('despachoEnvioModal');
                if (modalEl) bootstrap.Modal.getOrCreateInstance(modalEl).hide();
                actualizarUIBannerTracking(data.pedido);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al registrar despacho.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    function confirmarRecepcionPaquete(btn) {
        if (!confirm('¿Confirmas que recibiste el paquete en buenas condiciones? Esto finalizará la compra.')) return;
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/tracking/confirmar-recepcion/`)
            .then((data) => {
                actualizarUIBannerTracking(data.pedido);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al confirmar recepción.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    async function cambiarEstadoTracking(nuevoEstado, btn) {
        const textoOriginal = btn ? btn.innerHTML : '';
        if (btn) btn.disabled = true;

        try {
            const payload = { estado: nuevoEstado };

            // views.py exige coordenadas GPS dentro del perímetro de la sede al marcar 'en_sitio'
            if (nuevoEstado === 'en_sitio') {
                if (btn) {
                    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Obteniendo GPS...';
                }
                const coords = await obtenerUbicacionGPS();
                payload.latitud = coords.latitud;
                payload.longitud = coords.longitud;
            }

            const data = await postJsonSafe(
                `/conversations/${conversationId}/tracking/actualizar-estado/`,
                payload
            );

            if (nuevoEstado === 'en_camino' && data.pedido && data.pedido.id) {
                localStorage.setItem(`pedido_en_camino_${data.pedido.id}_${userId}`, 'true');
            }

            actualizarUIBannerTracking(data.pedido);
            loadMessages();
            notificarActualizacionSocket();
        } catch (err) {
            if (!err.banned) alert(err.message || 'Error al actualizar estado.');
        } finally {
            if (btn) {
                btn.disabled = false;
                if (textoOriginal) btn.innerHTML = textoOriginal;
            }
        }
    }

    function ejecutarReporteInasistencia(btn) {
        const esComprador = activePedido && activePedido.comprador_id === userId;
        const mensajeConfirm = esComprador
            ? '¿Confirmas que el vendedor no asistió tras la espera? Se cancelará la entrega y se le asignará 1 estrella de penalización.'
            : '¿Confirmas que el comprador no se presentó al punto de encuentro? Se cancelará la transacción y el producto volverá a estar disponible.';

        if (!confirm(mensajeConfirm)) return;
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/tracking/reportar-inasistencia/`)
            .then((data) => {
                if (data.pedido && data.pedido.id) {
                    localStorage.removeItem(`pedido_en_camino_${data.pedido.id}_${userId}`);
                }
                actualizarUIBannerTracking(data.pedido);
                loadMessages();
                notificarActualizacionSocket();
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al reportar inasistencia.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    // =========================================================================
    // VALIDACIÓN PRESENCIAL EXCLUSIVA CON CÓDIGO QR + GPS
    // =========================================================================
    function detenerEscanerQR() {
        if (html5QrScanner) {
            html5QrScanner.stop()
                .then(() => {
                    html5QrScanner.clear();
                    html5QrScanner = null;
                })
                .catch(() => {
                    html5QrScanner = null;
                });
        }
        qrValidacionEnCurso = false;
    }

    function abrirModalQR(rol) {
        const modalEl = document.getElementById('qrModal');
        if (!modalEl) return;
        const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
        const vistaComprador = document.getElementById('vista-comprador-qr');
        const vistaVendedor = document.getElementById('vista-vendedor-qr');

        if (rol === 'comprador') {
            vistaComprador.style.display = 'block';
            vistaVendedor.style.display = 'none';

            const qrContainer = document.getElementById('qrcode-container');
            qrContainer.innerHTML = '';

            if (activePedido && activePedido.token_qr && typeof QRCode !== 'undefined') {
                new QRCode(qrContainer, {
                    text: activePedido.token_qr,
                    width: 220,
                    height: 220,
                    colorDark: '#198754',
                    colorLight: '#ffffff',
                    correctLevel: QRCode.CorrectLevel.H
                });
            } else {
                qrContainer.innerHTML = '<p class="text-danger small mb-0">No se pudo cargar el token QR. Asegúrate de haber marcado "Llegué al punto" y recarga el chat.</p>';
            }
            modal.show();
        } else {
            vistaComprador.style.display = 'none';
            vistaVendedor.style.display = 'block';
            qrValidacionEnCurso = false;

            const statusEl = document.getElementById('qr-scanner-status');
            statusEl.innerHTML = '<span class="spinner-border spinner-border-sm text-success me-1"></span>Solicitando acceso a la cámara...';
            modal.show();

            setTimeout(iniciarEscanerCamaraQR, 300);
        }
    }

    function iniciarEscanerCamaraQR() {
        const statusEl = document.getElementById('qr-scanner-status');
        detenerEscanerQR();

        if (typeof Html5Qrcode === 'undefined') {
            statusEl.innerHTML = '<span class="text-danger">No se pudo cargar el módulo escáner QR.</span>';
            return;
        }

        html5QrScanner = new Html5Qrcode('qr-reader');
        html5QrScanner.start(
            { facingMode: 'environment' },
            { fps: 10, qrbox: { width: 230, height: 230 } },
            (decodedText) => {
                if (qrValidacionEnCurso) return;
                qrValidacionEnCurso = true;
                statusEl.innerHTML = '<span class="spinner-border spinner-border-sm text-primary me-1"></span>Verificando GPS y código QR...';
                validarQRVendedor(decodedText);
            },
            () => {}
        ).then(() => {
            statusEl.innerHTML = '<i class="bi bi-camera-video-fill text-success me-1"></i>Cámara activa: encuadra el QR del comprador';
        }).catch(() => {
            statusEl.innerHTML = '<span class="text-danger"><i class="bi bi-exclamation-triangle-fill me-1"></i>No se pudo acceder a la cámara. Verifica los permisos del navegador.</span>';
        });
    }

    async function validarQRVendedor(qrToken) {
        const statusEl = document.getElementById('qr-scanner-status');

        try {
            const payload = { qr_token: qrToken };

            // views.py exige coordenadas GPS al validar QR cuando el punto posee coordenadas
            if (activePedido && activePedido.latitud !== null && activePedido.longitud !== null) {
                const coords = await obtenerUbicacionGPS();
                payload.latitud = coords.latitud;
                payload.longitud = coords.longitud;
            }

            const data = await postJsonSafe(
                `/conversations/${conversationId}/tracking/validar-qr/`,
                payload
            );

            if (data.valido) {
                if (data.pedido && data.pedido.id) {
                    localStorage.removeItem(`pedido_en_camino_${data.pedido.id}_${userId}`);
                }
                detenerEscanerQR();
                const modalEl = document.getElementById('qrModal');
                if (modalEl) bootstrap.Modal.getOrCreateInstance(modalEl).hide();

                actualizarUIBannerTracking(data.pedido, false, true);
                loadMessages();
                notificarActualizacionSocket();
                alert('✅ ¡Código QR verificado con éxito! Entrega completada.');
            } else {
                statusEl.innerHTML = `<span class="text-danger fw-bold"><i class="bi bi-x-circle-fill me-1"></i>${escapeHtml(data.error || 'Código QR inválido.')}</span>`;
                setTimeout(() => {
                    qrValidacionEnCurso = false;
                    statusEl.innerHTML = '<i class="bi bi-camera-video-fill text-success me-1"></i>Apunta nuevamente al QR del comprador';
                }, 2000);
            }
        } catch (err) {
            if (err.banned) return;
            statusEl.innerHTML = `<span class="text-danger fw-bold"><i class="bi bi-x-circle-fill me-1"></i>${escapeHtml(err.message || 'Error al validar el código QR.')}</span>`;
            setTimeout(() => {
                qrValidacionEnCurso = false;
                statusEl.innerHTML = '<i class="bi bi-camera-video-fill text-success me-1"></i>Apunta nuevamente al QR del comprador';
            }, 2500);
        }
    }

    // =========================================================================
    // VALORACIÓN DE COMPRA
    // =========================================================================
    function abrirModalValoracion() {
        const ratingModalEl = document.getElementById('ratingModal');
        if (ratingModalEl) {
            bootstrap.Modal.getOrCreateInstance(ratingModalEl).show();
        }
    }

    function guardarValoracionProducto(btn) {
        const valoracion = parseInt(document.getElementById('input-rating-value').value, 10) || 5;
        const comentario = document.getElementById('input-rating-comment').value.trim();
        if (btn) btn.disabled = true;

        postJsonSafe(`/conversations/${conversationId}/valorar/`, { valoracion, comentario })
            .then((data) => {
                if (data.status === 'success') {
                    if (activePedido) {
                        activePedido.ya_valorado = true;
                        localStorage.setItem(`rating_dismissed_${activePedido.id}`, 'true');
                        actualizarUIBannerTracking(activePedido);
                    }
                    const ratingModalEl = document.getElementById('ratingModal');
                    if (ratingModalEl) bootstrap.Modal.getOrCreateInstance(ratingModalEl).hide();
                    alert('⭐ ' + data.message);
                } else {
                    alert('Error: ' + (data.message || 'No se pudo guardar la valoración.'));
                }
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al guardar valoración.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    // =========================================================================
    // MENSAJERÍA, RENDERIZADO Y WEBSOCKET
    // =========================================================================
    function scrollToBottom() {
        if (messageList) {
            messageList.scrollTop = messageList.scrollHeight;
        }
    }

    function escapeHtml(text) {
        if (text === null || text === undefined) return '';
        const div = document.createElement('div');
        div.textContent = String(text);
        return div.innerHTML;
    }

    function formatMessageText(text) {
        return escapeHtml(text).replace(/\n/g, '<br>');
    }

    function loadMessages() {
        fetch(`/conversations/${conversationId}/messages/`, { cache: 'no-store' })
            .then(async (response) => {
                const data = await response.json().catch(() => ({}));
                if (data && data.banned) {
                    manejarSuspension(data.error);
                    return null;
                }
                if (!response.ok) throw new Error('No se pudieron cargar los mensajes.');
                return data;
            })
            .then((data) => {
                if (!data || !messageList) return;
                messageList.innerHTML = '';

                actualizarUIBannerTracking(
                    data.pedido || null,
                    Boolean(data.producto_reservado),
                    Boolean(data.producto_vendido)
                );

                const mensajes = data.messages || [];

                if (!esAuditoriaAdmin && mensajes.length === 0 && !localStorage.getItem(storageNoticeKey)) {
                    mostrarAvisoSeguridadCompleto();
                }

                mensajes.forEach((message) => {
                    const li = document.createElement('li');
                    li.classList.add('message-item');
                    const msgId = Number(message.id);
                    const safeTimestamp = escapeHtml(message.timestamp);

                    if (message.sender.id === userId) {
                        const tickHtml = message.is_read
                            ? '<i class="bi bi-check2-all text-primary ms-1" title="Leído"></i>'
                            : '<i class="bi bi-check2-all text-secondary ms-1" title="Enviado"></i>';

                        li.classList.add('sent');
                        li.innerHTML = `
                            <p class="message-content">${formatMessageText(message.content)}</p>
                            <span class="message-timestamp">${safeTimestamp} ${tickHtml}</span>
                        `;
                    } else {
                        li.classList.add('received');
                        const reportBtnHtml = (!esAuditoriaAdmin && Number.isInteger(msgId))
                            ? `<button type="button" class="btn btn-link btn-sm text-danger p-0 ms-3 text-decoration-none" data-action="reportar-mensaje" data-message-id="${msgId}" title="Reportar mensaje"><i class="bi bi-flag"></i></button>`
                            : '';

                        li.innerHTML = `
                            <span class="message-sender">${escapeHtml(message.sender.first_name)}</span>
                            <p class="message-content">${formatMessageText(message.content)}</p>
                            <div class="d-flex justify-content-between align-items-center mt-1">
                                <span class="message-timestamp m-0">${safeTimestamp}</span>
                                ${reportBtnHtml}
                            </div>
                        `;
                    }
                    messageList.appendChild(li);
                });
                scrollToBottom();
            })
            .catch((error) => console.error('Error al cargar mensajes:', error));
    }

    function conectarChatWebSocket() {
        if (usuarioSuspendido || chatSocket) return;
        clearTimeout(reconnectTimer);
        reconnectTimer = null;

        const wsScheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
        const socket = new WebSocket(`${wsScheme}://${window.location.host}/ws/chat/${conversationId}/`);
        chatSocket = socket;

        socket.onopen = function () {
            const reconectado = reconnectAttempts > 0;
            reconnectAttempts = 0;
            if (reconectado) loadMessages();
            if (!esAuditoriaAdmin) {
                socket.send(JSON.stringify({ action: 'mark_as_read' }));
            }
        };

        socket.onmessage = function (e) {
            let data;
            try {
                data = JSON.parse(e.data);
            } catch {
                return;
            }

            if (data.type === 'error') {
                if (data.message) alert(data.message);
                return;
            }

            if (data.type === 'status') {
                if (!esAuditoriaAdmin && data.user_id !== userId) {
                    if (data.status === 'ping') {
                        socket.send(JSON.stringify({ action: 'reply_status' }));
                        return;
                    }
                    const statusElement = document.getElementById('user-status');
                    if (statusElement) {
                        statusElement.textContent = data.status;
                        if (data.status === 'En línea') {
                            statusElement.classList.replace('text-white-50', 'text-white');
                            statusElement.classList.add('fw-bold');
                            if (data.is_new) {
                                socket.send(JSON.stringify({ action: 'reply_status' }));
                            }
                        } else {
                            statusElement.classList.replace('text-white', 'text-white-50');
                            statusElement.classList.remove('fw-bold');
                        }
                    }
                }
            } else if (data.type === 'messages_read') {
                if (data.user_id !== userId) {
                    setTimeout(loadMessages, 300);
                }
            } else if (data.type === 'chat_update' || data.type === 'chat_message') {
                loadMessages();
                if (!esAuditoriaAdmin) {
                    setTimeout(() => {
                        if (chatSocket && chatSocket.readyState === WebSocket.OPEN) {
                            chatSocket.send(JSON.stringify({ action: 'mark_as_read' }));
                        }
                    }, 500);
                }
            }
        };

        socket.onclose = function () {
            chatSocket = null;
            if (usuarioSuspendido) return;
            const delay = Math.min(1000 * Math.pow(2, reconnectAttempts), 15000);
            reconnectAttempts++;
            reconnectTimer = setTimeout(conectarChatWebSocket, delay);
        };
    }

    function openReportModal(messageId) {
        const idInput = document.getElementById('report-message-id');
        const reasonInput = document.getElementById('report-reason');
        const modalEl = document.getElementById('reportMessageModal');
        if (!idInput || !reasonInput || !modalEl) return;

        idInput.value = Number(messageId);
        reasonInput.value = '';
        bootstrap.Modal.getOrCreateInstance(modalEl).show();
    }

    function submitMessageReport(btn) {
        const messageId = Number(document.getElementById('report-message-id').value);
        const reason = document.getElementById('report-reason').value.trim();
        if (reason.length < 3) {
            alert('Por favor, especifica un motivo válido de al menos 3 caracteres.');
            return;
        }
        if (btn) btn.disabled = true;

        postJsonSafe(`/mensajes/reportar/${messageId}/`, { reason })
            .then((data) => {
                alert(data.status || 'Reporte enviado exitosamente.');
                const modalEl = document.getElementById('reportMessageModal');
                if (modalEl) bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            })
            .catch((err) => {
                if (!err.banned) alert(err.message || 'Error al enviar el reporte.');
            })
            .finally(() => {
                if (btn) btn.disabled = false;
            });
    }

    // =========================================================================
    // INICIALIZACIÓN Y EVENT LISTENERS
    // =========================================================================
    inicializarAvisoSeguridadChat();

    if (!esAuditoriaAdmin && 'Notification' in window && Notification.permission === 'default') {
        Notification.requestPermission();
    }

    const btnPactar = document.getElementById('btn-pactar-entrega');
    if (btnPactar) btnPactar.addEventListener('click', openPactarEntregaModal);

    const btnAceptarAviso = document.getElementById('btn-aceptar-aviso-chat');
    if (btnAceptarAviso) btnAceptarAviso.addEventListener('click', aceptarAvisoSeguridadChat);

    const btnMostrarAviso = document.getElementById('btn-mostrar-aviso-chat');
    if (btnMostrarAviso) btnMostrarAviso.addEventListener('click', mostrarAvisoSeguridadCompleto);

    const btnConfirmarPropuesta = document.getElementById('btn-confirmar-propuesta');
    if (btnConfirmarPropuesta) {
        btnConfirmarPropuesta.addEventListener('click', function () {
            guardarPuntoEntrega(this);
        });
    }

    const btnEnviarDespacho = document.getElementById('btn-enviar-despacho');
    if (btnEnviarDespacho) {
        btnEnviarDespacho.addEventListener('click', function () {
            enviarCodigoSeguimiento(this);
        });
    }

    const btnGuardarValoracion = document.getElementById('btn-guardar-valoracion');
    if (btnGuardarValoracion) {
        btnGuardarValoracion.addEventListener('click', function () {
            guardarValoracionProducto(this);
        });
    }

    const btnSubmitReport = document.getElementById('btn-submit-report');
    if (btnSubmitReport) {
        btnSubmitReport.addEventListener('click', function () {
            submitMessageReport(this);
        });
    }

    // Delegación de eventos para los botones dinámicos del banner de tracking
    const trackingActions = document.getElementById('tracking-actions');
    if (trackingActions) {
        trackingActions.addEventListener('click', (e) => {
            const btn = e.target.closest('button[data-action]');
            if (!btn) return;
            const action = btn.dataset.action;

            if (action === 'abrir-valoracion') abrirModalValoracion();
            else if (action === 'aceptar-solicitud') responderSolicitud(true, btn);
            else if (action === 'rechazar-solicitud') responderSolicitud(false, btn);
            else if (action === 'cancelar-pedido') cancelarPedidoAcordado(btn);
            else if (action === 'abrir-despacho') abrirModalDespacho();
            else if (action === 'confirmar-recepcion') confirmarRecepcionPaquete(btn);
            else if (action === 'estado-en-camino') cambiarEstadoTracking('en_camino', btn);
            else if (action === 'estado-en-sitio') cambiarEstadoTracking('en_sitio', btn);
            else if (action === 'qr-comprador') abrirModalQR('comprador');
            else if (action === 'qr-vendedor') abrirModalQR('vendedor');
            else if (action === 'reportar-inasistencia') ejecutarReporteInasistencia(btn);
        });
    }

    // Delegación de eventos para el botón de reportar en la lista de mensajes
    if (messageList) {
        messageList.addEventListener('click', (e) => {
            const btn = e.target.closest('button[data-action="reportar-mensaje"]');
            if (!btn) return;
            openReportModal(btn.dataset.messageId);
        });
    }

    // Estrellas de valoración
    const stars = document.querySelectorAll('.star-item');
    const ratingInput = document.getElementById('input-rating-value');
    if (stars.length > 0 && ratingInput) {
        stars.forEach((star) => {
            star.addEventListener('click', function () {
                const val = parseInt(this.getAttribute('data-value'), 10);
                ratingInput.value = val;
                stars.forEach((s, idx) => {
                    if (idx < val) {
                        s.classList.replace('bi-star', 'bi-star-fill');
                    } else {
                        s.classList.replace('bi-star-fill', 'bi-star');
                    }
                });
            });
        });
    }

    const ratingModalEl = document.getElementById('ratingModal');
    if (ratingModalEl) {
        ratingModalEl.addEventListener('hidden.bs.modal', () => {
            if (activePedido && activePedido.id) {
                localStorage.setItem(`rating_dismissed_${activePedido.id}`, 'true');
            }
        });
    }

    const qrModalEl = document.getElementById('qrModal');
    if (qrModalEl) {
        qrModalEl.addEventListener('hidden.bs.modal', detenerEscanerQR);
    }

    // Envío de mensajes de chat
    const msgForm = document.getElementById('message-form');
    const btnSendMessage = document.getElementById('btn-send-message');
    if (msgForm && messageInput) {
        msgForm.addEventListener('submit', (event) => {
            event.preventDefault();
            if (envioMensajeEnCurso) return;

            const messageContent = messageInput.value.trim();
            if (!messageContent) return;

            if (messageContent.length > MAX_LONGITUD_MENSAJE_CHAT) {
                alert(`El mensaje excede el límite permitido de ${MAX_LONGITUD_MENSAJE_CHAT} caracteres.`);
                return;
            }

            if (PREFIJOS_RESERVADOS.some((prefijo) => messageContent.startsWith(prefijo))) {
                alert('Este símbolo inicial está reservado para notificaciones automáticas del sistema.');
                return;
            }

            envioMensajeEnCurso = true;
            if (btnSendMessage) btnSendMessage.disabled = true;

            postJsonSafe(`/conversations/${conversationId}/messages/send/`, { content: messageContent })
                .then(() => {
                    messageInput.value = '';
                    loadMessages();
                    notificarActualizacionSocket();
                })
                .catch((err) => {
                    if (!err.banned) alert(err.message || 'No se pudo enviar el mensaje.');
                })
                .finally(() => {
                    envioMensajeEnCurso = false;
                    if (btnSendMessage) btnSendMessage.disabled = false;
                    messageInput.focus();
                });
        });
    }

    loadMessages();
    window.addEventListener('online', conectarChatWebSocket);
    conectarChatWebSocket();
})();
