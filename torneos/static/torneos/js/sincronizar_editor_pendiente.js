(function() {
    const usuarioId = document.currentScript && document.currentScript.dataset.usuario;
    if (!usuarioId) return;
    const prefijo = 'pahevi-editor-pendientes-v1-' + usuarioId + '-';
    let trabajando = false;

    function csrfActual() {
        const coincidencia = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
        return coincidencia ? decodeURIComponent(coincidencia[1]) : '';
    }

    function clavesPendientes() {
        return Object.keys(localStorage).filter(clave => clave.startsWith(prefijo) && /^\d+$/.test(clave.slice(prefijo.length)));
    }

    function esCierre(accion) {
        return accion.destino.endsWith('/guardar-info-movil/')
            && accion.datos.some(([nombre, valor]) => nombre === 'estado' && valor === 'FINALIZADO');
    }

    async function sincronizarAlVolver() {
        if (trabajando || !navigator.onLine) return;
        trabajando = true;
        try {
            for (const claveCola of clavesPendientes()) {
                const partidoId = claveCola.slice(prefijo.length);
                let cola;
                try { cola = JSON.parse(localStorage.getItem(claveCola) || '[]'); }
                catch (error) { continue; }
                if (!Array.isArray(cola)) continue;
                for (const accion of cola.filter(item => !esCierre(item)).concat(cola.filter(esCierre))) {
                    const token = csrfActual();
                    const respuesta = await fetch('/partido/' + partidoId + '/sincronizar-accion/', {
                        method: 'POST', credentials: 'same-origin', cache: 'no-store',
                        headers: {'X-CSRFToken': token, 'Accept': 'application/json'},
                        body: new URLSearchParams({
                            clave: accion.clave, usuario_id: usuarioId, destino: accion.destino,
                            datos: JSON.stringify(accion.datos), csrfmiddlewaretoken: token
                        })
                    });
                    if (!respuesta.headers.get('content-type')?.includes('application/json')) break;
                    const resultado = await respuesta.json();
                    if (!respuesta.ok || !resultado.guardado) break;
                    const actual = JSON.parse(localStorage.getItem(claveCola) || '[]');
                    localStorage.setItem(claveCola, JSON.stringify(actual.filter(item => item.clave !== accion.clave)));
                    if (accion.destino.endsWith('/guardar-alineacion-movil/')) {
                        const equipo = accion.datos.find(([nombre]) => nombre === 'equipo');
                        if (equipo) {
                            const claveBorrador = 'borrador-alineacion-' + partidoId + '-' + equipo[1];
                            try {
                                const borrador = JSON.parse(localStorage.getItem(claveBorrador) || 'null');
                                if (borrador && borrador.guardadoEn <= accion.creadaEn) localStorage.removeItem(claveBorrador);
                            } catch (error) { /* Mantener para revisión manual. */ }
                        }
                    }
                }
            }
        } catch (error) {
            // Conservar pendientes; el editor muestra el detalle al abrir el partido.
        } finally {
            trabajando = false;
        }
    }

    window.addEventListener('online', sincronizarAlVolver);
    document.addEventListener('visibilitychange', function() {
        if (document.visibilityState === 'visible') sincronizarAlVolver();
    });
    window.setInterval(function() { if (clavesPendientes().length) sincronizarAlVolver(); }, 30000);
    sincronizarAlVolver();
})();
