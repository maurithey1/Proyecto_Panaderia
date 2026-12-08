/* static/js/pedidos_web_pos.js */

document.addEventListener('submit', async (e) => {
  const form = e.target.closest('form[data-form-avanzar-pedido]');
  if (!form) return;

  e.preventDefault();

  const boton = form.querySelector('button[type="submit"]');
  const estadoAnterior = form.querySelector('input[name="estado_actual"]')?.value || '';
  const estadoFiltro = form.querySelector('input[name="estado_filtro"]')?.value || 'PAGADO';

  if (boton) boton.disabled = true;

  try {
    const response = await fetch(form.action, {
      method: 'POST',
      body: new FormData(form),
      headers: {
        'X-Requested-With': 'XMLHttpRequest',
      },
    });

    const data = await response.json().catch(() => ({}));

    if (!response.ok || !data.ok) {
      if (typeof mostrarToast === 'function') {
        mostrarToast(
          data.error || 'No se pudo actualizar el estado del pedido.',
          response.status === 403 ? 'warning' : 'error'
        );
      }
      if (boton) boton.disabled = false;
      return;
    }

    if (typeof mostrarToast === 'function') {
      mostrarToast(data.mensaje || 'Estado del pedido actualizado.', 'success');
    }

    actualizarContadoresPedidosWeb(estadoAnterior, data.nuevo_estado);

    // Si estamos filtrando por una pestaña específica (ej. PAGADO), la tarjeta sale de esta vista
    const tarjeta = form.closest('.pweb-card');
    if (estadoFiltro !== 'TODOS' && tarjeta) {
      tarjeta.remove();
      if (!document.querySelector('.pweb-card')) {
        window.location.reload();
      }
    } else {
      window.location.reload();
    }
  } catch (err) {
    console.error('Error al avanzar estado del pedido web:', err);
    if (typeof mostrarToast === 'function') {
      mostrarToast('Error de conexión al actualizar el pedido.', 'error');
    }
    if (boton) boton.disabled = false;
  }
});

function actualizarContadoresPedidosWeb(estadoAnterior, nuevoEstado) {
  const obtenerBadge = (estado) =>
    document.querySelector(`.pweb-tab[href="?estado=${estado}"] .pweb-tab__badge`);

  const ajustarBadge = (estado, delta) => {
    const badge = obtenerBadge(estado);
    if (!badge) return;
    const actual = parseInt(badge.textContent.trim(), 10) || 0;
    badge.textContent = Math.max(0, actual + delta);
  };

  if (estadoAnterior) ajustarBadge(estadoAnterior, -1);
  if (nuevoEstado) ajustarBadge(nuevoEstado, 1);

  const pagados = parseInt(obtenerBadge('PAGADO')?.textContent.trim() || '0', 10) || 0;
  const preparacion = parseInt(obtenerBadge('PREPARACION')?.textContent.trim() || '0', 10) || 0;
  const listos = parseInt(obtenerBadge('LISTO')?.textContent.trim() || '0', 10) || 0;

  const contadorNum = document.querySelector('.pweb-contador-num');
  if (contadorNum) {
    contadorNum.textContent = pagados + preparacion + listos;
  }

  const contadorDetalle = document.querySelector('.pweb-contador-info small');
  if (contadorDetalle) {
    contadorDetalle.textContent = `${pagados} nuevos · ${preparacion} en prep. · ${listos} listos`;
  }
}