/* static/js/ui_menus.js */

function cerrarToast(toast) {
  if (!toast || !toast.isConnected || toast.dataset.cerrando === '1') return;
  toast.dataset.cerrando = '1';
  toast.classList.add('notificacion-toast--ocultando');

  const eliminar = () => {
    if (toast.isConnected) toast.remove();
  };

  toast.addEventListener('animationend', eliminar, { once: true });
  toast.addEventListener('transitionend', (e) => {
    if (e.target === toast && e.propertyName === 'max-height') {
      eliminar();
    }
  });
  setTimeout(eliminar, 350);
}

function programarCierreToast(toast, duracion = 3500) {
  if (!toast) return;
  setTimeout(() => cerrarToast(toast), duracion);
}

// Desvanecimiento automático de mensajes de Django al cargar la vista
document.addEventListener('DOMContentLoaded', () => {
  const toasts = document.querySelectorAll('.notificacion-toast');
  toasts.forEach((toast) => programarCierreToast(toast, 3500));
});

// Función global para disparar Toasts dinámicos desde JS cuando se necesite
function mostrarToast(mensaje, tipo = 'success', duracion = 3500) {
  let contenedor = document.getElementById('notificaciones-contenedor');
  if (!contenedor) {
    contenedor = document.createElement('div');
    contenedor.id = 'notificaciones-contenedor';
    contenedor.className = 'notificaciones-flotantes';
    contenedor.setAttribute('aria-live', 'polite');
    contenedor.setAttribute('aria-atomic', 'true');
    document.body.appendChild(contenedor);
  }

  const toast = document.createElement('div');
  toast.className = `notificacion-toast notificacion-toast--${tipo}`;

  const icono = tipo === 'success' ? '✓' : (tipo === 'error' ? '✕' : (tipo === 'warning' ? '⚠' : 'ℹ'));
  toast.innerHTML = `
    <div class="notificacion-toast__contenido">
      <span class="notificacion-toast__icono">${icono}</span>
      <span class="notificacion-toast__texto"></span>
    </div>
    <button type="button" class="notificacion-toast__cerrar" aria-label="Cerrar notificación">&times;</button>
  `;
  toast.querySelector('.notificacion-toast__texto').textContent = String(mensaje ?? '');
  toast.querySelector('.notificacion-toast__cerrar').addEventListener('click', () => cerrarToast(toast));

  contenedor.appendChild(toast);
  programarCierreToast(toast, duracion);
}

/* ==========================================
   INTERFAZ GENERAL: MENÚS DESPLEGABLES (DROPDOWNS)
   ========================================== */

// Menú de usuario en base.html
function toggleUsuarioMenu() {
  const dropdown = document.getElementById('usuarioDropdown');
  if (!dropdown) return;
  const activo = dropdown.classList.toggle('activo');
  const toggle = dropdown.querySelector('.usuario-dropdown__toggle');
  if (toggle) toggle.setAttribute('aria-expanded', String(activo));
}

// Menú de administrador en base_admin.html
function toggleAdminMenu() {
  const adminDropdown = document.getElementById('adminDropdown');
  const notifDropdown = document.getElementById('notifDropdown');

  // Cierra el menú de la campana si está abierto
  if (notifDropdown) {
    notifDropdown.classList.remove('activo');
  }

  if (adminDropdown) {
    adminDropdown.classList.toggle('activo');
  }
}

// Menú de notificaciones/campana en base_admin.html
function toggleNotifMenu() {
  const notifDropdown = document.getElementById('notifDropdown');
  const adminDropdown = document.getElementById('adminDropdown');
  const btnNotif = notifDropdown ? notifDropdown.querySelector('.admin-dropdown__toggle') : null;

  if (adminDropdown) adminDropdown.classList.remove('activo');

  if (notifDropdown) {
    const estaActivo = notifDropdown.classList.toggle('activo');
    if (btnNotif) btnNotif.setAttribute('aria-expanded', String(estaActivo));
  }
}

// Menú de cajero en base_cajero.html
function toggleCajeroMenu() {
  const dropdown = document.getElementById('cajeroDropdown');
  if (dropdown) {
    dropdown.classList.toggle('activo');
  }
}

// Cerrar cualquier menú al hacer clic fuera de él
window.addEventListener('click', function (e) {
  const usuarioDropdown = document.getElementById('usuarioDropdown');
  if (usuarioDropdown && !usuarioDropdown.contains(e.target)) {
    usuarioDropdown.classList.remove('activo');
    const toggle = usuarioDropdown.querySelector('.usuario-dropdown__toggle');
    if (toggle) toggle.setAttribute('aria-expanded', 'false');
  }

  const adminDropdown = document.getElementById('adminDropdown');
  if (adminDropdown && !adminDropdown.contains(e.target)) {
    adminDropdown.classList.remove('activo');
  }

  const notifDropdown = document.getElementById('notifDropdown');
  if (notifDropdown && !notifDropdown.contains(e.target)) {
    notifDropdown.classList.remove('activo');
  }

  const cajeroDropdown = document.getElementById('cajeroDropdown');
  if (cajeroDropdown && !cajeroDropdown.contains(e.target)) {
    cajeroDropdown.classList.remove('activo');
  }
});

/* ==========================================
   NOTIFICACIONES ADMIN: MARCAR COMO LEÍDA (AJAX)
   ========================================== */
document.addEventListener('submit', async (e) => {
  const form = e.target;
  if (!form.action || !form.action.includes('/notificaciones/marcar-leida/')) return;

  e.preventDefault();

  const boton = form.querySelector('button[type="submit"]');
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
        mostrarToast(data.error || 'No se pudo marcar la notificación como leída.', 'error');
      }
      if (boton) boton.disabled = false;
      return;
    }

    // Actualizar fila en gestion_notificaciones.html
    const fila = form.closest('.gmail-row');
    if (fila) {
      fila.classList.remove('gmail-row--unread');
      fila.classList.add('gmail-row--read');
      fila.querySelector('.punto-no-leido')?.remove();
      form.remove();
    }

    // Actualizar contador de la campana en base_admin.html y subfiltros
    if (typeof data.no_leidas === 'number') {
      const badgeCampana = document.querySelector('#notifDropdown .badge-contador-campana');
      if (badgeCampana) {
        if (data.no_leidas > 0) {
          badgeCampana.textContent = data.no_leidas;
        } else {
          badgeCampana.remove();
        }
      }

      const textoDropdown = document.querySelector('#notifMenu .admin-dropdown__header small');
      if (textoDropdown) {
        textoDropdown.textContent = `${data.no_leidas} no leídas`;
      }

      const subfiltroNoLeidas = document.querySelector('.subfiltro[href*="estado=NO_LEIDAS"]');
      if (subfiltroNoLeidas) {
        subfiltroNoLeidas.textContent = `Solo No Leídas (${data.no_leidas})`;
      }
    }
  } catch (err) {
    console.error('Error al marcar notificación como leída:', err);
    if (typeof mostrarToast === 'function') {
      mostrarToast('Error de conexión al actualizar la notificación.', 'error');
    }
    if (boton) boton.disabled = false;
  }
});