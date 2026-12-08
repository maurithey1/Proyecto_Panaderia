import re
import time
import unicodedata
import json
import csv
import os
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, F, IntegerField, OuterRef, Prefetch, Q, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce
from django.db.models import ProtectedError
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils.http import urlencode, url_has_allowed_host_and_scheme
from django.utils.dateparse import parse_date

from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.password_validation import validate_password
from django.core.validators import validate_email
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from urllib.parse import quote
from django.core.mail import EmailMessage
from django.core.cache import cache

from .webpay import obtener_transaccion_webpay, TIPOS_PAGO_WEBPAY
from .alertas import verificar_y_generar_alertas_stock
from .fidelizacion import (
    acreditar_puntos_pedido,
    aplicar_canje_en_pedido,
    calcular_maximo_canje,
    calcular_puntos_ganados,
    obtener_cuenta_puntos,
    revertir_puntos_venta_anulada,
)
from .models import (
    Categoria, Cliente, Cajero, Caja, DetallePedido, Insumo, Pago, Pedido, Producto,
    ProveedorInsumo, PuntosFidelizacion, Turno, Usuario, Administrador, ProduccionDiaria, Proveedor, Notificacion,
    OrdenCompra, DetalleOrdenCompra, HistorialPrecioInsumo, Merma, EnvaseInsumo, IngredienteReceta,
    ConsumoProduccion, MovimientoPuntos, TipoEnvase, 
)
from .templatetags.tienda import TIENDA
from .templatetags.formato import clp
from . import pedidos
from . import caja as caja_pos
from . import mermas as mermas_inventario
from . import recetas as recetas_productos
from . import kpis as metricas_kpi
from .disponibilidad import esta_disponible, resumen as resumen_de_disponibilidad
from .retiro import ahora as ahora_en_chile, dias_de_retiro, texto_retiro, validar_retiro
from .zona_despacho import leer_coordenadas, punto_en_zona
from .comprobante_pdf import generar_comprobante_pdf
from .orden_compra_pdf import generar_orden_compra_pdf
from .cotizaciones import comparar_cotizaciones as calcular_comparacion, limitar_sacos, tabla_comparativa_insumos
from .reporte_excel import (
    generar_libro_excel_kpis,
    sanear_celda_exportacion,
    SinDatosExportacion,
    RangoFechasInvalido,
)
from . import mercado

# ==========================================
# FUNCIONES DE CLIENTE: CATÁLOGO, CARRITO Y COMPRA
# ==========================================

PRODUCTOS_DESTACADOS = 4


def _entero_o_none(valor):
    """Convierte a int sin lanzar error: devuelve None si no es un número válido o es enorme."""
    try:
        numero = int(valor)
    except (TypeError, ValueError):
        return None
    return numero if numero.bit_length() <= 63 else None


def _turnos_activos():
    """Precarga los turnos activos de cada producto (para mostrar cuándo se vende)."""
    return Prefetch('turnos', queryset=Turno.objects.filter(activo=True))


def inicio(request):
    """Los 4 productos más vendidos. Redirige a paneles de gestión si es personal del sistema."""
    if request.user.is_authenticated:
        if getattr(request.user, 'es_administrador', False):
            if not _activar_o_leer_vista_previa(request):
                return redirect('inicio_admin')
        elif getattr(request.user, 'es_cajero', False):
            return redirect('inicio_cajero')
        
    _expirar_pedidos_webpay_vencidos()
    estados_validos = [estado for estado, _ in Pedido.ESTADOS if estado != 'CANCELADO']

    productos = (
        Producto.objects.filter(activo=True)
        .prefetch_related(_turnos_activos())
        .annotate(
            vendidos=Coalesce(
                Sum(
                    'detallepedido__cantidad',
                    filter=Q(detallepedido__pedido__estado__in=estados_validos),
                ),
                Decimal('0'),
            )
        )
        .order_by('-vendidos', 'nombre')[:PRODUCTOS_DESTACADOS]
    )

    return render(request, 'core/inicio.html', {'productos': productos})


BUSQUEDA_MAX_LARGO = 80
BUSQUEDA_MAX_PALABRAS = 6


def _sin_tildes(texto):
    """Minúsculas y sin tildes ('Berlinés' -> 'berlines'), para buscar como escribe la gente."""
    descompuesto = unicodedata.normalize('NFD', texto)
    return ''.join(c for c in descompuesto if unicodedata.category(c) != 'Mn').casefold()


def _palabras(texto):
    """Palabras de un texto sin tildes ni mayúsculas: 'Pan de Molde' -> ['pan', 'de', 'molde']."""
    return re.findall(r'[a-z0-9]+', _sin_tildes(texto))


def _posicion_de(palabra_buscada, palabras):
    """Índice de la primera palabra que EMPIEZA con lo buscado, o None."""
    formas = {palabra_buscada}
    for sufijo in ('es', 's'):
        if palabra_buscada.endswith(sufijo) and len(palabra_buscada) - len(sufijo) >= 3:
            formas.add(palabra_buscada[:-len(sufijo)])
    for indice, palabra in enumerate(palabras):
        if any(palabra.startswith(forma) for forma in formas):
            return indice
    return None


def _buscar_productos(productos, busqueda):
    """Productos que calzan con la búsqueda, del más al menos relevante."""
    terminos = _palabras(busqueda)[:BUSQUEDA_MAX_PALABRAS]
    if not terminos:
        return []

    encontrados = []
    for producto in productos.select_related('categoria'):
        en_nombre = _palabras(producto.nombre)
        en_categoria = _palabras(producto.categoria.nombre)
        if not all(_posicion_de(t, en_nombre + en_categoria) is not None for t in terminos):
            continue
        calza_categoria = all(_posicion_de(t, en_categoria) is not None for t in terminos)
        posiciones = [_posicion_de(t, en_nombre) for t in terminos]
        mejor_posicion = min((p for p in posiciones if p is not None), default=99)
        encontrados.append((
            (producto.stock <= 0, 0 if calza_categoria else 1, mejor_posicion, producto.nombre.casefold()),
            producto,
        ))
    return [producto for _, producto in sorted(encontrados, key=lambda par: par[0])]


def pedir(request):
    """Catálogo completo, público. Filtros combinables: ?categoria=<id>, ?turno=<id> y búsqueda ?q=."""
    _expirar_pedidos_webpay_vencidos()
    categorias = Categoria.objects.filter(productos__activo=True).distinct().order_by('nombre')

    productos = Producto.objects.filter(activo=True).prefetch_related(_turnos_activos()).order_by(
        Case(When(stock__gt=0, then=Value(0)), default=Value(1), output_field=IntegerField()),
        'nombre',
    )

    turnos = list(Turno.objects.filter(activo=True, productos__activo=True).distinct())
    ahora_cl = ahora_en_chile()
    turnos_ahora = [t.pk for t in turnos if t.rige_en(ahora_cl)]
    turno_actual = None
    turno_id = _entero_o_none(request.GET.get('turno', ''))
    if turno_id is not None:
        turno_actual = next((t for t in turnos if t.pk == turno_id), None)
    if turno_actual:
        sin_turnos = Producto.objects.exclude(turnos__activo=True).values('pk')
        en_el_turno = Producto.objects.filter(turnos=turno_actual).values('pk')
        productos = productos.filter(Q(pk__in=sin_turnos) | Q(pk__in=en_el_turno))

    categoria_actual = None
    categoria_id = _entero_o_none(request.GET.get('categoria', ''))
    if categoria_id is not None:
        categoria_actual = categorias.filter(pk=categoria_id).first()
        if categoria_actual:
            productos = productos.filter(categoria=categoria_actual)

    parametros = []
    if categoria_actual:
        parametros.append(f'categoria={categoria_actual.pk}')
    if turno_actual:
        parametros.append(f'turno={turno_actual.pk}')
    filtros_qs = ('?' + '&'.join(parametros)) if parametros else ''

    busqueda = request.GET.get('q', '').strip()[:BUSQUEDA_MAX_LARGO]
    if busqueda:
        productos = _buscar_productos(productos, busqueda)

    plantilla = 'core/_resultados_busqueda.html' if request.GET.get('parcial') == '1' else 'core/pedir.html'
    return render(request, plantilla, {
        'productos': productos,
        'categorias': categorias,
        'categoria_actual': categoria_actual,
        'turnos': turnos,
        'turno_actual': turno_actual,
        'turnos_ahora': turnos_ahora,
        'filtros_qs': filtros_qs,
        'busqueda': busqueda,
    })


@login_required
def mis_pedidos(request):
    """Muestra el historial de compras y pedidos realizados por el cliente autenticado."""
    if getattr(request.user, 'es_administrador', False):
        messages.info(request, 'Las cuentas de administrador no tienen historial de compras de cliente.')
        return redirect('inicio_admin')
    if getattr(request.user, 'es_cajero', False):
        messages.info(request, 'Las cuentas de cajero no tienen historial de compras de cliente.')
        return redirect('inicio_cajero')

    _expirar_pedidos_webpay_vencidos()

    cliente = getattr(request.user, 'perfil_cliente', None)
    if not cliente:
        pedidos_qs = Pedido.objects.none()
    else:
        pedidos_qs = (
            Pedido.objects.filter(cliente=cliente)
            .prefetch_related('detalles__producto')
            .select_related('pago')
            .order_by('-fecha')
        )

    return render(request, 'core/mis_pedidos.html', {'pedidos': pedidos_qs})


@login_required
def configuracion_cuenta(request):
    """Módulo de configuración personal, domicilio, puntos y eliminación de cuenta del cliente."""
    usuario = request.user
    es_personal = (
        getattr(usuario, 'es_administrador', False)
        or getattr(usuario, 'es_cajero', False)
        or usuario.is_staff
        or usuario.is_superuser
    )

    if es_personal:
        cliente = getattr(usuario, 'perfil_cliente', None)
    else:
        cliente, _ = Cliente.objects.get_or_create(
            user=usuario,
            defaults={'direccion': '', 'telefono': '+56 9'},
        )

    puntos_obj = PuntosFidelizacion.objects.filter(cliente=cliente).first() if cliente else None
    puntos_actuales = puntos_obj.puntos_acumulados if puntos_obj else 0
    total_pedidos = Pedido.objects.filter(cliente=cliente).count() if cliente else 0
    movimientos_puntos = (
        MovimientoPuntos.objects.filter(cliente=cliente).select_related('pedido')[:30]
        if cliente else []
    )

    seccion_activa = request.GET.get('seccion', 'perfil')
    if seccion_activa not in {'perfil', 'domicilio', 'fidelizacion', 'seguridad'}:
        seccion_activa = 'perfil'

    if request.method == 'POST':
        if es_personal:
            messages.warning(
                request,
                'Modo Vista Previa: la edición o eliminación de cuenta de cliente está deshabilitada para personal del sistema.'
            )
            return redirect('configuracion_cuenta')

        accion = request.POST.get('accion', '')

        if accion == 'actualizar_perfil':
            username = request.POST.get('username', '').strip()
            first_name = request.POST.get('first_name', '').strip()
            last_name = request.POST.get('last_name', '').strip()
            email = request.POST.get('email', '').strip().lower()
            telefono = normalizar_telefono(request.POST.get('telefono', '').strip())

            if not username or not first_name or not last_name or not email:
                messages.error(request, 'El nombre de usuario, nombre, apellidos y correo electrónico son obligatorios.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            try:
                UnicodeUsernameValidator()(username)
            except ValidationError:
                messages.error(request, 'El nombre de usuario solo puede contener letras, números y los caracteres @/./+/-/_.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            if Usuario.objects.filter(username__iexact=username).exclude(pk=usuario.pk).exists():
                messages.error(request, 'Ese nombre de usuario ya está en uso por otra cuenta.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            try:
                validate_email(email)
            except ValidationError:
                messages.error(request, 'Ingresa un correo electrónico válido.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            if Usuario.objects.filter(email__iexact=email).exclude(pk=usuario.pk).exists():
                messages.error(request, 'Ese correo electrónico ya está asociado a otra cuenta.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            if not validar_telefono_chileno(telefono):
                messages.error(request, 'Ingresa un teléfono válido de 9 dígitos (ej: +56 9 1234 5678).')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

            usuario.username = username
            usuario.first_name = first_name
            usuario.last_name = last_name
            usuario.email = email
            usuario.save(update_fields=['username', 'first_name', 'last_name', 'email'])

            cliente.telefono = telefono
            cliente.save(update_fields=['telefono'])

            messages.success(request, 'Tus datos personales fueron actualizados.')
            return redirect(f"{reverse('configuracion_cuenta')}?seccion=perfil")

        elif accion == 'actualizar_domicilio':
            direccion = request.POST.get('direccion', '').strip()
            if len(direccion) > 255:
                messages.error(request, 'La dirección no puede superar los 255 caracteres.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=domicilio")

            cliente.direccion = direccion
            cliente.save(update_fields=['direccion'])

            messages.success(request, 'Tu dirección de despacho fue guardada.')
            return redirect(f"{reverse('configuracion_cuenta')}?seccion=domicilio")

        elif accion == 'cambiar_contrasena':
            actual = request.POST.get('password_actual', '')
            nueva = request.POST.get('password_nueva', '')
            confirmar = request.POST.get('password_confirmar', '')

            if not usuario.check_password(actual):
                messages.error(request, 'La contraseña actual ingresada no es correcta.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=seguridad")

            if nueva != confirmar:
                messages.error(request, 'La nueva contraseña y su confirmación no coinciden.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=seguridad")

            try:
                validate_password(nueva, user=usuario)
            except ValidationError as e:
                for err in e.messages:
                    messages.error(request, err)
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=seguridad")

            usuario.set_password(nueva)
            usuario.save()
            update_session_auth_hash(request, usuario)
            messages.success(request, 'Contraseña actualizada correctamente.')
            return redirect(f"{reverse('configuracion_cuenta')}?seccion=seguridad")

        elif accion == 'eliminar_cuenta':
            confirmacion_pass = request.POST.get('confirmar_password_eliminar', '')
            if not usuario.check_password(confirmacion_pass):
                messages.error(request, 'Contraseña incorrecta. No se eliminó la cuenta.')
                return redirect(f"{reverse('configuracion_cuenta')}?seccion=seguridad")

            nombre_respaldo = usuario.get_full_name().strip() or usuario.username

            with transaction.atomic():
                Pedido.objects.filter(cliente=cliente, cliente_nombre_respaldo='').update(
                    cliente_nombre_respaldo=nombre_respaldo
                )
                logout(request)
                usuario.delete()

            messages.success(
                request,
                'Tu cuenta ha sido eliminada. Los registros históricos de tus compras se conservan como respaldo interno de ventas.'
            )
            return redirect('inicio')

    return render(request, 'core/configuracion_cuenta.html', {
        'cliente': cliente,
        'puntos_actuales': puntos_actuales,
        'total_pedidos': total_pedidos,
        'movimientos_puntos': movimientos_puntos,
        'seccion_activa': seccion_activa,
        'es_personal': es_personal,
    })


def _resumen_carrito_json(request, producto_id, mensaje="", tipo_mensaje="success"):
    """Helper para calcular totales y devolver respuesta JSON estandarizada."""
    carrito = request.session.get('carrito', {})
    if not isinstance(carrito, dict):
        carrito = {}

    cantidades = {}
    for p_id, cant in carrito.items():
        try:
            cantidades[int(p_id)] = int(cant)
        except (TypeError, ValueError):
            continue

    cant_unidades_item = cantidades.get(int(producto_id), 0)

    productos = Producto.objects.filter(pk__in=cantidades.keys(), activo=True)
    total_monto = sum(p.precio * cantidades[p.pk] for p in productos if p.pk in cantidades)
    
    producto_obj = next((p for p in productos if p.pk == int(producto_id)), None)
    subtotal_item = (producto_obj.precio * cant_unidades_item) if producto_obj else 0

    return JsonResponse({
        'ok': True,
        'producto_id': int(producto_id),
        'cantidad_item': cant_unidades_item,
        'cant_carrito': len(carrito),
        'subtotal_item_clp': clp(subtotal_item),
        'total_carrito_clp': clp(total_monto),
        'mensaje': mensaje,
        'tipo_mensaje': tipo_mensaje,
    })


@require_POST
def agregar_al_carrito(request):
    _expirar_pedidos_webpay_vencidos()
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    producto_id = _entero_o_none(request.POST.get('producto_id', ''))
    
    if producto_id is None:
        if es_ajax:
            return JsonResponse({'ok': False, 'error': 'Producto no identificado.'}, status=400)
        messages.error(request, 'No se pudo identificar el producto.')
        return redirect('pedir')

    producto = get_object_or_404(Producto, pk=producto_id, activo=True)
    carrito = request.session.get('carrito', {})
    if not isinstance(carrito, dict):
        carrito = {}

    clave = str(producto.pk)
    cantidad = carrito.get(clave, 0)
    if not isinstance(cantidad, int) or cantidad < 0:
        cantidad = 0

    if producto.stock <= cantidad:
        msg = f'No hay más stock disponible de {producto.nombre}.'
        if es_ajax:
            return _resumen_carrito_json(request, producto.pk, mensaje=msg, tipo_mensaje='error')
        messages.error(request, msg)
        return redirect(request.META.get('HTTP_REFERER') or 'pedir')

    carrito[clave] = cantidad + 1
    request.session['carrito'] = carrito
    msg = f'{producto.nombre} se agregó al carrito.'

    if es_ajax:
        return _resumen_carrito_json(request, producto.pk, mensaje=msg, tipo_mensaje='success')

    messages.success(request, msg)
    return redirect(request.META.get('HTTP_REFERER') or 'pedir')


def carrito(request):
    """Muestra el carrito de la sesión con los datos reales de cada producto."""
    _expirar_pedidos_webpay_vencidos()
    carrito_sesion = request.session.get('carrito', {})
    if not isinstance(carrito_sesion, dict):
        carrito_sesion = {}

    cantidades = {}
    for producto_id, cantidad in carrito_sesion.items():
        try:
            producto_id = int(producto_id)
            cantidad = int(cantidad)
        except (TypeError, ValueError):
            continue
        if producto_id > 0 and cantidad > 0:
            cantidades[producto_id] = cantidad

    productos = Producto.objects.filter(
        pk__in=cantidades,
        activo=True,
    ).prefetch_related(_turnos_activos()).order_by('nombre')
    items = []
    ids_validos = set()
    total = Decimal('0.00')
    for producto in productos:
        cantidad = cantidades[producto.pk]
        subtotal = producto.precio * cantidad
        total += subtotal
        ids_validos.add(producto.pk)
        items.append({
            'producto': producto,
            'cantidad': cantidad,
            'subtotal': subtotal,
        })

    carrito_normalizado = {
        str(producto_id): cantidad
        for producto_id, cantidad in cantidades.items()
        if producto_id in ids_validos
    }
    if carrito_sesion != carrito_normalizado:
        request.session['carrito'] = carrito_normalizado
        if len(carrito_normalizado) < len(cantidades):
            messages.warning(request, 'Se quitaron del carrito productos que ya no están disponibles.')

    direccion_guardada = ''
    puntos_disponibles = 0
    info_canje = {'max_puntos': 0, 'max_descuento': 0, 'porcentaje_maximo': 80, 'minimo_pago': 100}
    es_cliente_fidelizacion = False

    if request.user.is_authenticated:
        cliente_perfil = Cliente.objects.filter(user=request.user).first()
        if cliente_perfil:
            direccion_guardada = cliente_perfil.direccion or ''
            es_cliente_fidelizacion = True
            cuenta_pts = obtener_cuenta_puntos(cliente_perfil)
            puntos_disponibles = cuenta_pts.puntos_acumulados
            info_canje = calcular_maximo_canje(total, puntos_disponibles)

    puntos_estimados_compra = calcular_puntos_ganados(total)

    turnos_por_producto = []
    restricciones = []
    for item in items:
        turnos = list(item['producto'].turnos.all())
        if turnos:
            turnos_por_producto.append(turnos)
            restricciones.append({
                'nombre': item['producto'].nombre,
                'turnos': '; '.join(turno.descripcion for turno in turnos),
            })
    agenda = dias_de_retiro(turnos_por_producto=turnos_por_producto)
    sin_horas_por_productos = bool(turnos_por_producto) and not agenda and bool(dias_de_retiro())

    productos_agotados = [
        item['producto'].nombre
        for item in items
        if item['producto'].stock <= 0
    ]
    productos_stock_parcial = [
        f"{item['producto'].nombre} (disponible: {int(item['producto'].stock) if item['producto'].unidad_medida != 'kg' else item['producto'].stock})"
        for item in items
        if 0 < item['producto'].stock < item['cantidad']
    ]

    return render(request, 'core/carrito.html', {
        'items': items,
        'total': total,
        'direccion_guardada': direccion_guardada,
        'retiro_dias': agenda,
        'restricciones': restricciones,
        'sin_horas_por_productos': sin_horas_por_productos,
        'carrito_tiene_stock': not productos_agotados and not productos_stock_parcial,
        'productos_agotados': productos_agotados,
        'productos_stock_parcial': productos_stock_parcial,
        'es_cliente_fidelizacion': es_cliente_fidelizacion,
        'puntos_disponibles': puntos_disponibles,
        'info_canje': info_canje,
        'puntos_estimados_compra': puntos_estimados_compra,
    })


@require_POST
def disminuir_del_carrito(request, producto_id):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    carrito_sesion = request.session.get('carrito', {})
    if isinstance(carrito_sesion, dict):
        clave = str(producto_id)
        cantidad = carrito_sesion.get(clave, 0)
        if isinstance(cantidad, int) and cantidad > 1:
            carrito_sesion[clave] = cantidad - 1
        else:
            carrito_sesion.pop(clave, None)
        request.session['carrito'] = carrito_sesion

    if es_ajax:
        return _resumen_carrito_json(request, producto_id, mensaje="Cantidad actualizada.")

    return redirect(request.META.get('HTTP_REFERER') or 'carrito')


@require_POST
def quitar_del_carrito(request, producto_id):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    carrito_sesion = request.session.get('carrito', {})
    if isinstance(carrito_sesion, dict):
        carrito_sesion.pop(str(producto_id), None)
        request.session['carrito'] = carrito_sesion

    msg = 'Producto quitado del carrito.'
    if es_ajax:
        return _resumen_carrito_json(request, producto_id, mensaje=msg, tipo_mensaje='info')

    messages.success(request, msg)
    return redirect(request.META.get('HTTP_REFERER') or 'carrito')


@require_POST
def finalizar_compra(request):
    """Crea el pedido pendiente, descuenta el stock e inicia el pago con Webpay Plus."""
    if request.user.is_authenticated and (
        getattr(request.user, 'es_administrador', False)
        or getattr(request.user, 'es_cajero', False)
    ):
        messages.warning(request, 'Modo Vista Previa: las compras reales están deshabilitadas para personal interno del sistema.')
        return redirect('carrito')

    _expirar_pedidos_webpay_vencidos()
    carrito_sesion = request.session.get('carrito', {})
    if not isinstance(carrito_sesion, dict) or not carrito_sesion:
        messages.error(request, 'Tu carrito está vacío.')
        return redirect('carrito')

    metodo_pago = request.POST.get('metodo_pago', 'WEBPAY').strip().upper()
    if metodo_pago != 'WEBPAY':
        messages.error(request, 'Selecciona un método de pago válido.')
        return redirect('carrito')

    tipo_entrega = request.POST.get('tipo_entrega', 'RETIRO')
    if tipo_entrega not in {'RETIRO', 'DESPACHO'}:
        messages.error(request, 'Selecciona una opción de entrega válida.')
        return redirect('carrito')

    direccion = request.POST.get('direccion_despacho', '').strip()
    if tipo_entrega == 'DESPACHO' and not direccion:
        messages.error(request, 'Ingresa la dirección para el despacho.')
        return redirect('carrito')

    if tipo_entrega == 'DESPACHO':
        if not re.search(r'\d|\bs\s*/?\s*n\b|\bsin\s+n[uú]mero\b', direccion, re.IGNORECASE):
            messages.error(request, 'Agrega el número de tu dirección (o S/N si no tiene).')
            return redirect('carrito')

        detalles = request.POST.get('detalles_entrega', '').strip()
        if detalles:
            direccion = f'{direccion} ({detalles})'
        if len(direccion) > 255:
            messages.error(request, 'La dirección y los detalles son demasiado largos (máximo 255 caracteres).')
            return redirect('carrito')

        coordenadas = leer_coordenadas(request.POST.get('latitud'), request.POST.get('longitud'))
        if coordenadas is None:
            messages.error(
                request,
                'No pudimos confirmar tu ubicación en el mapa. Busca tu dirección y confirma '
                'el punto, o elige retiro en tienda.',
            )
            return redirect('carrito')
        if not punto_en_zona(*coordenadas):
            messages.error(
                request,
                'Tu dirección está fuera de la zona de despacho marcada en el mapa. '
                f"Puedes retirar tu pedido en la tienda ({TIENDA['direccion']}).",
            )
            return redirect('carrito')

    cantidades = {}
    for producto_id, cantidad in carrito_sesion.items():
        try:
            producto_id = int(producto_id)
            cantidad = int(cantidad)
        except (TypeError, ValueError):
            messages.error(request, 'El carrito contiene un producto inválido.')
            return redirect('carrito')
        if producto_id <= 0 or cantidad <= 0:
            messages.error(request, 'El carrito contiene una cantidad inválida.')
            return redirect('carrito')
        cantidades[producto_id] = cantidad

    productos_del_carrito = list(
        Producto.objects.filter(pk__in=cantidades, activo=True).prefetch_related(_turnos_activos())
    )
    turnos_por_producto = [turnos for turnos in (list(p.turnos.all()) for p in productos_del_carrito) if turnos]
    etiqueta_agenda = 'Entrega programada' if tipo_entrega == 'DESPACHO' else 'Retiro programado'
    texto_agenda = ''
    fecha_elegida = request.POST.get('fecha_retiro', '').strip()
    hora_elegida = request.POST.get('hora_retiro', '').strip()
    if fecha_elegida or hora_elegida:
        fecha, hora, error = validar_retiro(fecha_elegida, hora_elegida, turnos_por_producto=turnos_por_producto)
        if error:
            messages.error(request, error)
            return redirect('carrito')
        texto_agenda = f'{etiqueta_agenda}: {texto_retiro(fecha, hora)}'
    else:
        momento = ahora_en_chile()
        fuera_de_turno = [p for p in productos_del_carrito if not esta_disponible(list(p.turnos.all()), momento)]
        if fuera_de_turno:
            nombres = ', '.join(p.nombre for p in fuera_de_turno)
            messages.error(request, f'Ahora no se vende: {nombres}. Elige un día y una hora de la agenda.')
            return redirect('carrito')

    if tipo_entrega == 'DESPACHO':
        direccion_final = f'{direccion} · {texto_agenda}' if texto_agenda else direccion
        if len(direccion_final) > 255:
            messages.error(
                request,
                'La dirección y los detalles son demasiado largos para sumarles la hora de entrega '
                '(máximo 255 caracteres). Acórtalos.',
            )
            return redirect('carrito')
    else:
        direccion_final = texto_agenda

    try:
        puntos_a_canjear = max(0, int(request.POST.get('puntos_a_canjear') or 0))
    except (ValueError, TypeError):
        puntos_a_canjear = 0

    with transaction.atomic():
        productos = list(
            Producto.objects.select_for_update()
            .filter(pk__in=cantidades, activo=True)
            .order_by('pk')
        )
        if len(productos) != len(cantidades):
            messages.error(request, 'Uno o más productos ya no están disponibles.')
            return redirect('carrito')

        agotados = [
            producto.nombre
            for producto in productos
            if producto.stock <= 0
        ]
        insuficientes = [
            producto.nombre
            for producto in productos
            if 0 < producto.stock < cantidades[producto.pk]
        ]
        if agotados or insuficientes:
            partes_msg = []
            if agotados:
                partes_msg.append(
                    'Sin stock disponible (agotado): ' + ', '.join(agotados) + '. Quítalo de tu carrito para continuar.'
                )
            if insuficientes:
                partes_msg.append(
                    'Stock insuficiente para: ' + ', '.join(insuficientes) + '. Ajusta la cantidad en tu carrito.'
                )
            messages.error(request, ' '.join(partes_msg))
            return redirect('carrito')

        total = sum(
            (producto.precio * cantidades[producto.pk] for producto in productos),
            Decimal('0.00'),
        )
        cliente = None
        if request.user.is_authenticated:
            cliente = Cliente.objects.filter(user=request.user).first()

        pedido = Pedido.objects.create(
            cliente=cliente,
            estado='PENDIENTE',
            canal='WEB',
            tipo_entrega=tipo_entrega,
            direccion_despacho=direccion_final,
            subtotal_bruto=total,
            total=total,
        )
        for producto in productos:
            cantidad = cantidades[producto.pk]
            subtotal = producto.precio * cantidad
            DetallePedido.objects.create(
                pedido=pedido,
                producto=producto,
                cantidad=cantidad,
                precio_unitario=producto.precio,
                subtotal=subtotal,
            )
            producto.stock -= cantidad
            producto.save(update_fields=['stock'])

        if puntos_a_canjear > 0 and cliente:
            aplicar_canje_en_pedido(pedido, puntos_a_canjear)

        pago = Pago.objects.create(
            pedido=pedido,
            monto=pedido.total,
            metodo='Webpay Plus',
            estado='PENDIENTE',
            codigo_autorizacion='',
        )

    buy_order = f"ORD-{pedido.pk}"
    if not request.session.session_key:
        request.session.save()
    session_id = request.session.session_key
    amount = int(round(float(pedido.total)))
    return_url = request.build_absolute_uri('/carrito/webpay-confirmar/')

    tx = obtener_transaccion_webpay()
    try:
        response = tx.create(buy_order, session_id, amount, return_url)
    except Exception:
        pedidos.cancelar_pendiente(pedido.pk, 'FALLIDO')
        messages.error(
            request,
            'No pudimos conectar con Transbank. No se realizó ningún cobro: intenta de nuevo en unos minutos.',
        )
        return redirect('carrito')

    token_ws = response.get('token')
    pago.codigo_autorizacion = token_ws
    pago.save(update_fields=['codigo_autorizacion'])
    request.session['webpay_pedido_id'] = pedido.pk
    request.session['webpay_token'] = token_ws

    return redirect(f"{response['url']}?token_ws={token_ws}")


WEBPAY_VIGENCIA_MIN = 20
WEBPAY_TOPE_SIN_RESPUESTA_HORAS = 24
WEBPAY_CONCILIAR_POR_VUELTA = 3
WEBPAY_REINTENTO_SEG = 60
WEBPAY_TOKEN_MIN = 40


def _reembolso_aceptado(respuesta):
    if not isinstance(respuesta, dict):
        return False
    tipo = respuesta.get('type')
    if tipo == 'REVERSED':
        return respuesta.get('response_code', 0) == 0
    if tipo == 'NULLIFIED':
        return respuesta.get('response_code') == 0
    return False


def _reembolsar_pago(tx, pedido_id, token, monto):
    try:
        respuesta = tx.refund(token, int(monto))
    except Exception:
        respuesta = None
    if not _reembolso_aceptado(respuesta):
        pedidos.marcar_pago(pedido_id, 'REEMBOLSO_PENDIENTE', codigo_autorizacion=token)
        return False
    pedidos.marcar_pago(pedido_id, 'REEMBOLSADO', codigo_autorizacion=token)
    return True


def _datos_de_pago(respuesta):
    tipo = TIPOS_PAGO_WEBPAY.get(respuesta.get('payment_type_code', ''), 'Tarjeta')
    return f'Webpay Plus ({tipo})', respuesta.get('authorization_code', '')


def _conciliar_pedido_vencido(tx, pedido):
    token = pedido.pago.codigo_autorizacion or ''
    if len(token) < WEBPAY_TOKEN_MIN:
        pedidos.cancelar_pendiente(pedido.pk, 'EXPIRADO')
        return

    try:
        respuesta = tx.status(token)
    except Exception:
        edad = timezone.now() - pedido.fecha
        if edad > timedelta(hours=WEBPAY_TOPE_SIN_RESPUESTA_HORAS):
            pedidos.cancelar_pendiente(pedido.pk, 'EXPIRADO')
        else:
            cache.set(f'webpay-conciliar-{pedido.pk}', 1, WEBPAY_REINTENTO_SEG)
        return

    if respuesta.get('status') == 'AUTHORIZED' and respuesta.get('response_code') == 0:
        metodo, codigo = _datos_de_pago(respuesta)
        resultado, _ = pedidos.aprobar_pago(pedido.pk, respuesta.get('amount', 0), metodo, codigo)
        if resultado == pedidos.MONTO_DISTINTO:
            _reembolsar_pago(tx, pedido.pk, token, respuesta.get('amount', 0))
        return

    pedidos.cancelar_pendiente(pedido.pk, 'EXPIRADO')


def _expirar_pedidos_webpay_vencidos():
    limite = timezone.now() - timedelta(minutes=WEBPAY_VIGENCIA_MIN)
    vencidos = list(
        Pedido.objects.filter(estado='PENDIENTE', fecha__lt=limite, pago__metodo__startswith='Webpay')
        .select_related('pago').order_by('pk')
    )
    if not vencidos:
        return
    tx = obtener_transaccion_webpay()
    consultados = 0
    for pedido in vencidos:
        if cache.get(f'webpay-conciliar-{pedido.pk}'):
            continue
        if consultados >= WEBPAY_CONCILIAR_POR_VUELTA:
            break
        consultados += 1
        _conciliar_pedido_vencido(tx, pedido)


def _respuesta_resuelta_webpay(tx, token_ws, intentos=3, espera=1.0):
    for intento in range(intentos):
        try:
            respuesta = tx.status(token_ws)
        except Exception:
            respuesta = None
        if respuesta and respuesta.get('status') not in (None, 'INITIALIZED'):
            return respuesta
        if intento < intentos - 1:
            time.sleep(espera)
    return None


def _es_su_pedido(request, pedido):
    if request.session.get('webpay_pedido_id') == pedido.pk:
        return True
    return (
        request.user.is_authenticated
        and Pedido.objects.filter(pk=pedido.pk, cliente__user=request.user).exists()
    )


@require_POST
def iniciar_pago_webpay(request, pedido_id=None):
    if pedido_id is None:
        pedido_id = request.session.get('webpay_pedido_id')

    pedido = get_object_or_404(Pedido, pk=pedido_id)
    if not _es_su_pedido(request, pedido):
        raise Http404

    if pedido.estado == 'PAGADO':
        messages.info(request, 'Este pedido ya se encuentra pagado.')
        return redirect('comprobante_pedido', pedido_id=pedido.pk)
    if pedido.estado != 'PENDIENTE':
        messages.error(request, 'Este pedido ya no está disponible para pagar. Vuelve a armar tu carrito.')
        return redirect('carrito')

    buy_order = f"ORD-{pedido.pk}"
    if not request.session.session_key:
        request.session.save()
    session_id = request.session.session_key
    amount = int(round(float(pedido.total)))
    return_url = request.build_absolute_uri('/carrito/webpay-confirmar/')

    tx = obtener_transaccion_webpay()
    try:
        response = tx.create(buy_order, session_id, amount, return_url)
    except Exception as e:
        print(f"Error Webpay: {str(e)}") 
        messages.error(request, "No fue posible conectar con la pasarela de pago. Por favor, intente nuevamente.")
        return redirect('carrito')

    token_ws = response.get('token')
    request.session['webpay_pedido_id'] = pedido.pk
    request.session['webpay_token'] = token_ws

    pago, _ = Pago.objects.get_or_create(
        pedido=pedido,
        defaults={
            'monto': pedido.total,
            'metodo': 'Webpay Plus',
            'estado': 'PENDIENTE',
            'codigo_autorizacion': token_ws,
        }
    )
    pago.codigo_autorizacion = token_ws
    pago.save(update_fields=['codigo_autorizacion'])

    return redirect(f"{response['url']}?token_ws={token_ws}")


@csrf_exempt
def webpay_confirmar(request):
    token_ws = request.POST.get('token_ws') or request.GET.get('token_ws')
    tbk_token = request.POST.get('TBK_TOKEN') or request.GET.get('TBK_TOKEN')
    tbk_orden_compra = request.POST.get('TBK_ORDEN_COMPRA') or request.GET.get('TBK_ORDEN_COMPRA')

    # Recuperar IDs de pedido y token desde la sesión
    pedido_id_session = request.session.get('webpay_pedido_id')
    ultimo_pedido_id = request.session.get('webpay_ultimo_pedido_id')
    ultimo_token = request.session.get('webpay_token')

    # 0. Reconocer recarga de una transacción ya aprobada (evita re-confirmar en Transbank o dar error)
    if not tbk_token and not tbk_orden_compra:
        pedido_ya_procesado = None
        if ultimo_pedido_id and (not token_ws or ultimo_token == token_ws):
            pedido_ya_procesado = Pedido.objects.filter(
                pk=ultimo_pedido_id,
                estado__in=['PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO'],
            ).first()

        if pedido_ya_procesado:
            request.session['carrito'] = {}
            request.session.pop('webpay_pedido_id', None)
            boletas = request.session.get('boletas_simuladas', [])
            if not isinstance(boletas, list):
                boletas = []
            if pedido_ya_procesado.pk not in boletas:
                boletas.append(pedido_ya_procesado.pk)
            request.session['boletas_simuladas'] = boletas

            messages.info(
                request,
                f'Esta transacción ya fue procesada anteriormente (Venta N° {pedido_ya_procesado.pk}). '
                'No se creó un pedido duplicado ni se descontó stock nuevamente.'
            )
            if (
                pedido_ya_procesado.canal in ('POS', 'PRESENCIAL')
                or getattr(request.user, 'es_cajero', False)
                or getattr(request.user, 'es_administrador', False)
            ):
                return redirect('inicio_cajero')
            return redirect('comprobante_pedido', pedido_id=pedido_ya_procesado.pk)

    def _restaurar_carrito_si_vacio(pedido_obj):
        if pedido_obj and getattr(pedido_obj, 'canal', None) == 'WEB':
            if not request.session.get('carrito'):
                carrito_recuperado = {}
                for det in pedido_obj.detalles.all():
                    cant = int(det.cantidad)
                    if cant > 0:
                        carrito_recuperado[str(det.producto_id)] = cant
                if carrito_recuperado:
                    request.session['carrito'] = carrito_recuperado

    # Helper interno para determinar si redirigir al Terminal POS o al Carrito Web
    def _redirigir_segun_origen(pedido_obj=None, mensaje="", tipo_msg="warning"):
        _restaurar_carrito_si_vacio(pedido_obj)
        if mensaje:
            if tipo_msg == 'error':
                messages.error(request, mensaje)
            elif tipo_msg == 'info':
                messages.info(request, mensaje)
            elif tipo_msg == 'success':
                messages.success(request, mensaje)
            else:
                messages.warning(request, mensaje)

        es_pos = False
        if pedido_obj and getattr(pedido_obj, 'canal', None) in ('POS', 'PRESENCIAL'):
            es_pos = True
        elif request.user.is_authenticated and (getattr(request.user, 'es_cajero', False) or getattr(request.user, 'es_administrador', False)):
            es_pos = True

        return redirect('inicio_cajero' if es_pos else 'carrito')

    # 1. Pago cancelado voluntariamente por el usuario en Transbank
    if tbk_token:
        tokens = [t for t in (tbk_token, token_ws) if t]
        pedido = (
            Pedido.objects.filter(estado='PENDIENTE', pago__codigo_autorizacion__in=tokens)
            .first()
        )
        if not pedido and pedido_id_session:
            pedido = Pedido.objects.filter(pk=pedido_id_session, estado='PENDIENTE').first()

        if pedido:
            pedidos.cancelar_pendiente(pedido.pk, 'CANCELADO')
        
        request.session.pop('webpay_pedido_id', None)
        return _redirigir_segun_origen(
            pedido,
            'El pago no se completó en Webpay. Se canceló la operación, el stock reservado volvió al inventario y puedes intentarlo de nuevo.',
            'warning'
        )

    # 2. Tiempo de espera agotado (Timeout en Transbank)
    if not token_ws and not tbk_token and tbk_orden_compra:
        pedido_id = None
        if tbk_orden_compra.startswith('ORD-'):
            pedido_id = _entero_o_none(tbk_orden_compra[len('ORD-'):])

        pedido = None
        if pedido_id and pedido_id_session == pedido_id:
            pedido = Pedido.objects.filter(pk=pedido_id, estado='PENDIENTE').first()
            if pedido:
                pedidos.cancelar_pendiente(pedido.pk, 'EXPIRADO')
            request.session.pop('webpay_pedido_id', None)

        return _redirigir_segun_origen(
            pedido,
            'Se agotó el tiempo límite para pagar en Webpay. La compra fue anulada y el stock está disponible.',
            'warning'
        )

    # 3. Sin token de confirmación de Transbank (Retorno con error o expirado)
    if not token_ws:
        pedido = Pedido.objects.filter(pk=pedido_id_session, estado='PENDIENTE').first() if pedido_id_session else None
        if pedido:
            pedidos.cancelar_pendiente(pedido.pk, 'EXPIRADO')
        
        request.session.pop('webpay_pedido_id', None)
        return _redirigir_segun_origen(
            pedido,
            'No se recibió el token de confirmación de Transbank. La transacción fue anulada y el stock restaurado.',
            'error'
        )

    tx = obtener_transaccion_webpay()
    try:
        response = tx.commit(token_ws)
    except Exception:
        response = _respuesta_resuelta_webpay(tx, token_ws)
        if response is None:
            pedido = Pedido.objects.filter(pk=pedido_id_session, estado='PENDIENTE').first() if pedido_id_session else None
            return _redirigir_segun_origen(
                pedido,
                'Estamos confirmando tu pago con Transbank. Espera unos segundos y revisa el estado de tu pedido.',
                'info'
            )

    buy_order = response.get('buy_order', '')
    pedido_id = None
    if buy_order.startswith('ORD-'):
        try:
            pedido_id = int(buy_order.replace('ORD-', ''))
        except ValueError:
            pass
    if not pedido_id:
        pedido_id = pedido_id_session

    if not pedido_id or not Pedido.objects.filter(pk=pedido_id).exists():
        raise Http404

    pedido = Pedido.objects.get(pk=pedido_id)
    response_code = response.get('response_code')
    status = response.get('status')

    # 4. Pago Aprobado Exitosamente
    if response_code == 0 and status == 'AUTHORIZED':
        metodo, cod_autorizacion = _datos_de_pago(response)
        monto = response.get('amount', 0)
        resultado, pedido = pedidos.aprobar_pago(pedido_id, monto, metodo, cod_autorizacion)

        if resultado in (pedidos.PAGADO, pedidos.YA_PAGADO, pedidos.REACTIVADO):
            request.session['carrito'] = {}
            request.session.pop('webpay_pedido_id', None)
            request.session['webpay_ultimo_pedido_id'] = pedido.pk
            request.session['webpay_token'] = token_ws

            boletas = request.session.get('boletas_simuladas', [])
            if not isinstance(boletas, list):
                boletas = []
            if pedido.pk not in boletas:
                boletas.append(pedido.pk)
            request.session['boletas_simuladas'] = boletas

            if resultado == pedidos.YA_PAGADO:
                messages.info(
                    request,
                    f'Esta transacción ya fue procesada anteriormente (Venta N° {pedido.pk}). '
                    'No se creó un pedido duplicado ni se descontó stock nuevamente.'
                )
            else:
                messages.success(
                    request,
                    f'¡Pago aprobado con éxito en Webpay! Venta N° {pedido.pk} realizada. Autorización: {cod_autorizacion}'
                )
            
            # Si la venta se hizo desde la Terminal POS, vuelve a la Terminal del Cajero
            if pedido.canal in ('POS', 'PRESENCIAL') or getattr(request.user, 'es_cajero', False) or getattr(request.user, 'es_administrador', False):
                return redirect('inicio_cajero')

            return redirect('comprobante_pedido', pedido_id=pedido.pk)

        # Reembolso en caso de pago tardío o descalce
        reembolsado = _reembolsar_pago(tx, pedido.pk, token_ws, monto)
        request.session.pop('webpay_pedido_id', None)
        motivo = 'El tiempo del pedido venció' if resultado == pedidos.SIN_STOCK else 'El monto no coincide'
        msg_final = (
            f'{motivo}. Te devolvimos el pago automáticamente.'
            if reembolsado
            else f'{motivo}. No pudimos completar la devolución automática: contacta soporte con la Orden N° {pedido.pk}.'
        )
        return _redirigir_segun_origen(pedido, msg_final, 'warning' if reembolsado else 'error')

    # 5. Pago Rechazado por Transbank / Banco
    pedidos.cancelar_pendiente(pedido.pk, 'RECHAZADO')
    request.session.pop('webpay_pedido_id', None)
    return _redirigir_segun_origen(
        pedido,
        'El pago fue rechazado por Webpay o el banco emisor. La venta fue anulada y el stock restaurado.',
        'error'
    )

def _redirigir_comprobante_denegado(request):
    messages.error(request, 'No tienes acceso a este comprobante o el pedido no existe.')
    if request.user.is_authenticated:
        if getattr(request.user, 'es_administrador', False):
            return redirect('inicio_admin')
        if getattr(request.user, 'es_cajero', False):
            return redirect('inicio_cajero')
        return redirect('mis_pedidos')
    return redirect('inicio')


def _puede_ver_comprobante(request, pedido):
    """
    Reglas de acceso al comprobante (HTML y PDF):
    - Personal interno (cajero/administrador): puede ver cualquier comprobante.
    - Usuario autenticado: solo pedidos asociados a su propio perfil de cliente
      (nunca pedidos de otros clientes ni compras anónimas/invitado).
    - Invitado (no autenticado): solo pedidos sin cliente asignado cuyo ID esté
      en `boletas_simuladas` dentro de su sesión actual.
    """
    if request.user.is_authenticated:
        if getattr(request.user, 'es_cajero', False) or getattr(request.user, 'es_administrador', False):
            return True
        return bool(pedido.cliente_id and pedido.cliente.user_id == request.user.id)

    boletas = request.session.get('boletas_simuladas', [])
    return (
        pedido.cliente_id is None
        and isinstance(boletas, list)
        and pedido.pk in boletas
    )


def comprobante_pedido(request, pedido_id):
    """
    Muestra la página con el comprobante formal de la compra o pedido realizado.
    """
    pedido = (
        Pedido.objects.prefetch_related('detalles__producto')
        .select_related('pago', 'cliente')
        .filter(pk=pedido_id)
        .first()
    )
    if pedido is None or not _puede_ver_comprobante(request, pedido):
        return _redirigir_comprobante_denegado(request)

    template_base = (
        'core/base_cajero.html'
        if (getattr(request.user, 'es_cajero', False) or getattr(request.user, 'es_administrador', False))
        else 'core/base.html'
    )

    return render(request, 'core/comprobante_pedido.html', {
        'pedido': pedido,
        'template_base': template_base,
    })


def descargar_comprobante_pdf(request, pedido_id):
    """
    Genera y permite descargar el comprobante en formato PDF para el pedido especificado.
    """
    pedido = (
        Pedido.objects.prefetch_related('detalles__producto')
        .select_related('pago', 'cliente__user')
        .filter(pk=pedido_id)
        .first()
    )
    if pedido is None or not _puede_ver_comprobante(request, pedido):
        return _redirigir_comprobante_denegado(request)

    pdf_bytes = generar_comprobante_pdf(pedido, TIENDA)

    respuesta = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposicion = 'attachment' if request.GET.get('descargar') == '1' else 'inline'
    respuesta['Content-Disposition'] = f'{disposicion}; filename="comprobante_pedido_{pedido.pk}.pdf"'
    return respuesta


def producto_detalle(request, pk):
    producto = get_object_or_404(
        Producto.objects.select_related('categoria').prefetch_related(_turnos_activos()),
        pk=pk, activo=True,
    )
    turnos = list(producto.turnos.all())
    disponible_ahora, vuelve = resumen_de_disponibilidad(turnos, ahora_en_chile())
    plantilla = 'core/_producto_detalle.html' if request.GET.get('parcial') == '1' else 'core/producto.html'
    return render(request, plantilla, {
        'p': producto,
        'turnos_del_producto': turnos,
        'disponible_ahora': disponible_ahora,
        'vuelve': vuelve,
    })

# ==========================================
# FUNCIONES DE CLIENTE: CATÁLOGO, CARRITO Y COMPRA
# ==========================================

# Pagina informativa del local, con mapa y datos de contacto

def local(request):
    return render(request, 'core/local.html')

# Funcion de redireccionamiento según el rol del usuario autenticado

def redireccionar_por_rol(user):
    if getattr(user, 'es_administrador', False):
        return redirect('inicio_admin')
    elif getattr(user, 'es_cajero', False):
        return redirect('inicio_cajero')
    return redirect('inicio')

# ========================================================================================
# FUNCIONES DE ADMINISTRADOR: GESTIÓN DE USUARIOS, INVENTARIO, PROVEEDORES Y REPORTES
# ========================================================================================

def admin_required(view_func):
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, 'Debe iniciar sesión para acceder a esta sección.')
            return redirect('login')
        if not request.user.es_administrador:
            messages.error(request, 'No tiene permisos de administrador para acceder a esta página.')
            return redirect('inicio')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


@admin_required
def inicio_admin(request):
    request.session.pop('admin_preview', None)

    productos_stock = Producto.objects.filter(activo=True).order_by('stock', 'nombre')
    proveedores = list(Proveedor.objects.filter(activo=True).order_by('nombre_proveedor'))
    insumos = list(Insumo.objects.all().order_by('nombre'))

    # Consultar cotizaciones activas ordenadas de menor a mayor precio para detectar mejores ofertas
    cotizaciones = (
        ProveedorInsumo.objects
        .filter(proveedor__activo=True)
        .select_related('proveedor')
        .order_by('insumo_id', 'precio_ofrecido')
    )
    mejor_cotizacion = {}
    total_cotizaciones = {}
    for cot in cotizaciones:
        total_cotizaciones[cot.insumo_id] = total_cotizaciones.get(cot.insumo_id, 0) + 1
        if cot.insumo_id not in mejor_cotizacion:
            mejor_cotizacion[cot.insumo_id] = cot

    insumos_por_proveedor = {}
    for insumo in insumos:
        oferta = mejor_cotizacion.get(insumo.pk)
        insumo.mejor_oferta = (
            oferta
            if oferta and oferta.precio_ofrecido < insumo.precio_saco
            else None
        )
        insumo.total_cotizaciones = total_cotizaciones.get(insumo.pk, 0)

        clave_prov = (insumo.proveedor_nombre or '').strip().lower()
        if clave_prov:
            insumos_por_proveedor.setdefault(clave_prov, []).append(insumo)

    for prov in proveedores:
        prov.insumos_asociados = insumos_por_proveedor.get(
            prov.nombre_proveedor.strip().lower(), []
        )

    datos_graficos = metricas_kpi.obtener_graficos_inicio_admin()

    contexto = {
        'productos_stock': productos_stock,
        'proveedores_insumos': proveedores,
        'datos_graficos_inicio': datos_graficos,
    }
    return render(request, 'core/inicio_admin.html', contexto)


@admin_required
def dashboard_kpis(request):
    periodo = request.GET.get('periodo', 'todo')
    desde = request.GET.get('desde', None)
    hasta = request.GET.get('hasta', None)

    datos_kpi = metricas_kpi.calcular_metricas_kpi(periodo=periodo, desde=desde, hasta=hasta)

    contexto = {
        'kpi': datos_kpi,
        'periodo_seleccionado': periodo,
        'desde_seleccionado': desde or '',
        'hasta_seleccionado': hasta or '',
        'tienda': TIENDA,
    }
    return render(request, 'core/dashboard_kpis.html', contexto)


@admin_required
@require_GET
def detalle_kpi(request):
    """Devuelve en JSON el detalle de ventas del canal, producto o categoría marcado en un gráfico."""
    datos = metricas_kpi.detalle_kpi(
        request.GET.get('tipo', ''),
        request.GET.get('valor', ''),
        periodo=request.GET.get('periodo', 'mes'),
        desde=request.GET.get('desde') or None,
        hasta=request.GET.get('hasta') or None,
    )
    if datos is None:
        return JsonResponse({'error': 'Elemento no válido.'}, status=400)
    return JsonResponse(datos)


@admin_required
@require_GET
def exportar_kpis_excel(request):
    """
    Genera y descarga un libro oficial en formato Microsoft Excel (.xlsx)
    con estilos visuales de alta calidad, banner institucional de Panadería Los Tres SpA,
    múltiples hojas (Ventas, Detalle por Ítem y KPIs), formato cebra,
    bordes contables y fórmulas nativas de suma y cálculo en pesos chilenos ($ CLP).
    Si el rango es inválido o no tiene transacciones, informa al administrador sin descargar archivo.
    """
    periodo = request.GET.get('periodo', 'todo')
    desde = request.GET.get('desde') or None
    hasta = request.GET.get('hasta') or None

    try:
        bytes_excel = generar_libro_excel_kpis(periodo=periodo, desde=desde, hasta=hasta)
    except RangoFechasInvalido as motivo:
        messages.error(request, str(motivo))
        return redirect('dashboard_kpis')
    except SinDatosExportacion as motivo:
        messages.warning(request, str(motivo))
        parametros = {'periodo': periodo}
        if desde:
            parametros['desde'] = desde
        if hasta:
            parametros['hasta'] = hasta
        return redirect(f"{reverse('dashboard_kpis')}?{urlencode(parametros)}")

    nombre_archivo = f"reporte_excel_panaderia_{periodo}_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response = HttpResponse(
        bytes_excel,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'
    return response


@admin_required
@require_GET
def exportar_kpis_csv(request):
    """
    Exporta las ventas y transacciones a un archivo CSV ordenado y formateado para Excel.
    Compatible con Microsoft Excel en Windows mediante UTF-8 con BOM, directiva 'sep=;' y columnas reales del modelo.
    """

    def _fmt_cantidad_csv(valor, unidad='unid'):
        dec = Decimal(str(valor or 0)).normalize()
        if unidad == 'kg' and dec != dec.to_integral_value():
            return format(dec, 'f').replace('.', ',')
        return str(int(dec))

    periodo = request.GET.get('periodo', 'todo')
    desde = request.GET.get('desde') or None
    hasta = request.GET.get('hasta') or None
    formato = request.GET.get('formato', 'transaccional')

    rango = metricas_kpi._obtener_rango_fechas(periodo, desde, hasta)
    inicio = rango.get('inicio_actual')
    fin = rango.get('fin_actual')

    estados_validos = ['PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO']
    pedidos_qs = Pedido.objects.filter(estado__in=estados_validos)
    if inicio and fin:
        pedidos_qs = pedidos_qs.filter(fecha__gte=inicio, fecha__lte=fin)

    pedidos_qs = pedidos_qs.order_by('id')

    nombre_archivo = f"reporte_ventas_{periodo}_{timezone.now().strftime('%Y%m%d_%H%M%S')}.csv"
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'

    response.write('\ufeff')
    response.write('sep=;\r\n')

    writer = csv.writer(response, delimiter=';', quoting=csv.QUOTE_MINIMAL)

    if formato == 'detallado':
        # Encabezados de tabla relacional por ítem vendido (19 columnas)
        writer.writerow([
            'N° Detalle',
            'N° Pedido',
            'Fecha y Hora',
            'Canal de Venta',
            'Estado Pedido',
            'Código Producto',
            'Nombre del Producto',
            'Categoría',
            'Unidad Medida',
            'Cantidad',
            'Precio Unitario ($ CLP)',
            'Subtotal Ítem ($ CLP)',
            'Total del Pedido ($ CLP)',
            'Modalidad Entrega',
            'Tipo de Cliente',
            'Cliente',
            'Cajero Responsable',
            'Medio de Pago',
            'Código Comprobante',
        ])

        detalles_qs = (
            DetallePedido.objects.filter(pedido__in=pedidos_qs)
            .select_related(
                'pedido', 'pedido__cliente', 'pedido__cliente__user',
                'pedido__cajero', 'pedido__cajero__user', 'pedido__pago',
                'producto', 'producto__categoria'
            )
            .order_by('pedido__id', 'id')
        )

        suma_unidades = Decimal('0')
        suma_subtotales = 0

        for d in detalles_qs:
            ped = d.pedido
            pago = getattr(ped, 'pago', None)

            if ped.cliente and ped.cliente.user:
                cliente_nombre = ped.cliente.user.get_full_name().strip() or ped.cliente.user.username
            elif ped.cliente_nombre_respaldo:
                cliente_nombre = ped.cliente_nombre_respaldo
            else:
                cliente_nombre = ped.nombre_cliente_display

            categoria_nombre = d.producto.categoria.nombre if d.producto.categoria else 'Sin Categoría'
            unidad_txt = 'kg' if d.producto.unidad_medida == 'kg' else 'un.'
            fecha_str = ped.fecha.astimezone(timezone.get_current_timezone()).strftime('%Y-%m-%d %H:%M:%S')

            suma_unidades += Decimal(str(d.cantidad or 0))
            suma_subtotales += int(d.subtotal)

            writer.writerow([sanear_celda_exportacion(col) for col in [
                d.id,
                ped.id,
                fecha_str,
                ped.nombre_canal_display,
                ped.get_estado_display(),
                d.producto.id,
                d.producto.nombre,
                categoria_nombre,
                unidad_txt,
                _fmt_cantidad_csv(d.cantidad, d.producto.unidad_medida),
                int(d.precio_unitario),
                int(d.subtotal),
                int(ped.total),
                ped.get_tipo_entrega_display(),
                ped.tipo_cliente_display,
                cliente_nombre,
                ped.nombre_cajero_display,
                pago.metodo if pago else 'Sin registro',
                (pago.codigo_autorizacion if pago and pago.codigo_autorizacion else 'N/A'),
            ]])

        writer.writerow([
            'TOTALES',
            f'{detalles_qs.count()} registros',
            '-', '-', '-', '-', '-', '-', '-',
            _fmt_cantidad_csv(suma_unidades, 'kg'),
            '-',
            suma_subtotales,
            suma_subtotales,
            '-', '-', '-', '-', '-', '-',
        ])

    else:
        # Encabezados de tabla transaccional (21 columnas)
        writer.writerow([
            'N° Pedido',
            'Fecha y Hora',
            'Canal de Venta',
            'Estado Pedido',
            'Modalidad de Entrega',
            'Dirección / Franja de Entrega',
            'Tipo de Cliente',
            'Cliente',
            'Correo Electrónico',
            'Teléfono Contacto',
            'Cajero Responsable',
            'Medio de Pago',
            'Estado del Pago',
            'Código Comprobante',
            'Cantidad Total',
            'Detalle de Productos Comprados',
            'Subtotal Bruto ($ CLP)',
            'Descuento Puntos ($ CLP)',
            'Puntos Canjeados',
            'Puntos Ganados',
            'Monto Total Venta ($ CLP)',
        ])

        pedidos_con_relaciones = (
            pedidos_qs
            .select_related('cliente', 'cliente__user', 'cajero', 'cajero__user', 'pago')
            .prefetch_related('detalles', 'detalles__producto')
        )

        total_pedidos = 0
        total_unidades_general = Decimal('0')
        total_bruto_general = 0
        total_descuento_general = 0
        total_pts_canjeados = 0
        total_pts_ganados = 0
        total_monto_general = 0

        for p in pedidos_con_relaciones:
            pago = getattr(p, 'pago', None)

            cliente_email = 'N/A'
            cliente_telefono = 'N/A'
            if p.cliente and p.cliente.user:
                cliente_nombre = p.cliente.user.get_full_name().strip() or p.cliente.user.username
                cliente_email = p.cliente.user.email or 'N/A'
                cliente_telefono = (p.cliente.telefono or '').strip() or 'N/A'
            elif p.cliente_nombre_respaldo:
                cliente_nombre = p.cliente_nombre_respaldo
            else:
                cliente_nombre = p.nombre_cliente_display

            metodo_pago = pago.metodo if pago else 'Sin registro'
            estado_pago = pago.estado if pago else 'N/A'
            codigo_auth = (pago.codigo_autorizacion if pago and pago.codigo_autorizacion else 'N/A')

            detalles_list = list(p.detalles.all())
            unidades_pedido = sum((Decimal(str(d.cantidad or 0)) for d in detalles_list), Decimal('0'))
            desglose_items = ' | '.join([
                f"{d.producto.nombre} ({_fmt_cantidad_csv(d.cantidad, d.producto.unidad_medida)} "
                f"{'kg' if d.producto.unidad_medida == 'kg' else 'un.'} - ${int(d.subtotal):,} CLP)".replace(',', '.')
                for d in detalles_list
            ]) if detalles_list else 'Sin ítems'

            fecha_local = p.fecha.astimezone(timezone.get_current_timezone()).strftime('%Y-%m-%d %H:%M:%S')

            bruto_int = int(p.subtotal_bruto) if p.subtotal_bruto else int(p.total)
            desc_int = int(p.descuento_puntos or 0)
            pts_canj = int(p.puntos_canjeados or 0)
            pts_gan = int(p.puntos_ganados or 0)
            monto_int = int(p.total)

            total_pedidos += 1
            total_unidades_general += unidades_pedido
            total_bruto_general += bruto_int
            total_descuento_general += desc_int
            total_pts_canjeados += pts_canj
            total_pts_ganados += pts_gan
            total_monto_general += monto_int

            writer.writerow([sanear_celda_exportacion(col) for col in [
                p.id,
                fecha_local,
                p.nombre_canal_display,
                p.get_estado_display(),
                p.get_tipo_entrega_display(),
                p.direccion_entrega_display,
                p.tipo_cliente_display,
                cliente_nombre,
                cliente_email,
                cliente_telefono,
                p.nombre_cajero_display,
                metodo_pago,
                estado_pago,
                codigo_auth,
                _fmt_cantidad_csv(unidades_pedido, 'kg'),
                desglose_items,
                bruto_int,
                desc_int,
                pts_canj,
                pts_gan,
                monto_int,
            ]])

        writer.writerow([
            'TOTALES',
            f'{total_pedidos} transacciones',
            '-', '-', '-', '-', '-', '-', '-', '-', '-', '-', '-', '-',
            _fmt_cantidad_csv(total_unidades_general, 'kg'),
            f'{total_pedidos} pedidos analizados',
            total_bruto_general,
            total_descuento_general,
            total_pts_canjeados,
            total_pts_ganados,
            total_monto_general,
        ])

    return response

@admin_required
def gestion_usuarios(request):
    clientes = Cliente.objects.select_related('user', 'puntos').all().order_by('-user__date_joined')
    personal = Usuario.objects.filter(
        rol__in=['ADMINISTRADOR', 'CAJERO']
    ).select_related('perfil_cajero', 'perfil_admin').order_by('rol', 'username')

    contexto = {
        'clientes': clientes,
        'personal': personal,
        'jornadas_cajero': Cajero.JORNADAS,
    }
    return render(request, 'core/gestion_usuarios.html', contexto)


@admin_required
@require_POST
def crear_personal(request):
    username = request.POST.get('username', '').strip()
    first_name = request.POST.get('first_name', '').strip()
    last_name = request.POST.get('last_name', '').strip()
    email = request.POST.get('email', '').strip().lower()
    password = request.POST.get('password', '')
    rol = request.POST.get('rol', 'CAJERO')
    jornada = request.POST.get('jornada', 'ROTATIVO').strip()
    if jornada not in dict(Cajero.JORNADAS):
        jornada = 'ROTATIVO'

    try:
        num_caja = max(1, int(request.POST.get('num_caja_asignada', 1)))
    except (ValueError, TypeError):
        num_caja = 1

    if not username or not email or not password:
        messages.error(request, 'El nombre de usuario, correo electrónico y contraseña son obligatorios.')
        return redirect('gestion_usuarios')

    try:
        validate_email(email)
    except ValidationError:
        messages.error(request, 'Ingresa un correo electrónico válido.')
        return redirect('gestion_usuarios')

    try:
        UnicodeUsernameValidator()(username)
    except ValidationError:
        messages.error(request, 'El nombre de usuario solo puede contener letras, números y los caracteres @/./+/-/_.')
        return redirect('gestion_usuarios')

    if Usuario.objects.filter(username__iexact=username).exists():
        messages.error(request, 'El nombre de usuario ya está registrado.')
        return redirect('gestion_usuarios')

    if Usuario.objects.filter(email__iexact=email).exists():
        messages.error(request, 'El correo electrónico ya está en uso por otra cuenta.')
        return redirect('gestion_usuarios')

    try:
        with transaction.atomic():
            user = Usuario.objects.create_user(
                username=username,
                email=email,
                password=password,
                first_name=first_name,
                last_name=last_name,
                rol=rol,
                is_staff=True
            )
            if rol == 'CAJERO':
                Cajero.objects.create(
                    user=user,
                    num_caja_asignada=num_caja,
                    jornada=jornada,
                )
            elif rol == 'ADMINISTRADOR':
                Administrador.objects.create(user=user, nivel_acceso='TOTAL')

            messages.success(request, f'Usuario "{username}" ({rol}) registrado con éxito.')
    except Exception as e:
        messages.error(request, f'Error al crear el usuario: {str(e)}')

    return redirect('gestion_usuarios')


@admin_required
@require_POST
def editar_personal(request, pk):
    user = get_object_or_404(Usuario, pk=pk)

    user.first_name = request.POST.get('first_name', '').strip()
    user.last_name = request.POST.get('last_name', '').strip()
    user.email = request.POST.get('email', '').strip().lower()
    nuevo_rol = request.POST.get('rol', user.rol)
    jornada = request.POST.get('jornada', 'ROTATIVO').strip()
    if jornada not in dict(Cajero.JORNADAS):
        jornada = 'ROTATIVO'

    try:
        num_caja = max(1, int(request.POST.get('num_caja_asignada', 1)))
    except (ValueError, TypeError):
        num_caja = 1

    if nuevo_rol not in {'ADMINISTRADOR', 'CAJERO'}:
        messages.error(request, 'El rol seleccionado no es válido.')
        return redirect('gestion_usuarios')

    if user.pk == request.user.pk and nuevo_rol != 'ADMINISTRADOR':
        messages.error(request, 'No puedes quitarte el rol de administrador a tu propia cuenta.')
        return redirect('gestion_usuarios')

    if not user.email:
        messages.error(request, 'El correo electrónico es obligatorio.')
        return redirect('gestion_usuarios')

    try:
        validate_email(user.email)
    except ValidationError:
        messages.error(request, 'Ingresa un correo electrónico válido.')
        return redirect('gestion_usuarios')

    if Usuario.objects.filter(email__iexact=user.email).exclude(pk=user.pk).exists():
        messages.error(request, 'El correo electrónico ya está en uso por otra cuenta.')
        return redirect('gestion_usuarios')

    with transaction.atomic():
        if nuevo_rol != user.rol:
            if nuevo_rol == 'ADMINISTRADOR':
                Cajero.objects.filter(user=user).delete()
                Administrador.objects.get_or_create(user=user, defaults={'nivel_acceso': 'TOTAL'})
            elif nuevo_rol == 'CAJERO':
                Administrador.objects.filter(user=user).delete()
                Cajero.objects.get_or_create(
                    user=user,
                    defaults={'num_caja_asignada': num_caja, 'jornada': jornada},
                )

        user.rol = nuevo_rol
        user.is_superuser = (nuevo_rol == 'ADMINISTRADOR')
        user.is_staff = (nuevo_rol in ['ADMINISTRADOR', 'CAJERO'])

        campos_actualizar = ['rol', 'is_superuser', 'is_staff', 'first_name', 'last_name', 'email']
        nueva_pass = request.POST.get('password', '').strip()
        if nueva_pass:
            user.set_password(nueva_pass)
            campos_actualizar.append('password')

        user.save(update_fields=campos_actualizar)

        if user.rol == 'CAJERO':
            cajero, _ = Cajero.objects.get_or_create(user=user)
            cajero.num_caja_asignada = num_caja
            cajero.jornada = jornada
            cajero.save(update_fields=['num_caja_asignada', 'jornada'])

    messages.success(request, f'Datos del usuario "{user.username}" actualizados correctamente.')
    return redirect('gestion_usuarios')


@admin_required
@require_POST
def desactivar_usuario(request, pk):
    usuario = get_object_or_404(Usuario, pk=pk)
    if usuario.pk == request.user.pk:
        messages.error(request, 'No puedes desactivar tu propia cuenta de administrador.')
        return redirect('gestion_usuarios')

    usuario.is_active = False
    usuario.save()
    messages.success(request, f'El usuario {usuario.username} ha sido desactivado.')
    return redirect('gestion_usuarios')


@admin_required
@require_POST
def reactivar_usuario(request, pk):
    usuario = get_object_or_404(Usuario, pk=pk)
    usuario.is_active = True
    usuario.save()
    messages.success(request, f'El usuario "{usuario.username}" ha sido reactivado exitosamente.')
    return redirect('gestion_usuarios')


def _redireccion_segura(request, fallback):
    """Redirige a `next` solo si pertenece al mismo host; de lo contrario usa `fallback`."""
    next_url = (request.POST.get('next') or '').strip()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(next_url)
    return redirect(fallback)


@admin_required
def gestion_inventario(request):
    # Cuántos envases le quedan a cada insumo, cuántos están en uso y el tipo del último que llegó
    con_stock = Q(envases__restante__gt=0)
    insumos = Insumo.objects.annotate(
        envases_con_stock=Count('envases', filter=con_stock),
        envases_en_uso=Count('envases', filter=con_stock & Q(envases__restante__lt=F('envases__contenido'))),
        tipo_envase=Subquery(
            EnvaseInsumo.objects.filter(insumo=OuterRef('pk')).order_by('-fecha_ingreso', '-pk').values('tipo')[:1]
        ),
    ).order_by('codigo', 'nombre')

    proveedores = Proveedor.objects.all().order_by('-activo', 'nombre_proveedor')

    siguiente_id = _siguiente_codigo_insumo()     # se muestra en "Agregar insumo"; se asigna al guardar

    todos_los_productos = list(
        Producto.objects.select_related('categoria').prefetch_related('turnos')
        .annotate(ingredientes_receta=Count('receta__ingredientes'))    # 0: "Sin receta"
        .order_by('categoria__nombre', 'nombre')
    )
    for prod in todos_los_productos:
        cat_es_horno = prod.categoria.es_horno if prod.categoria else False
        prod.es_horneado = cat_es_horno or (prod.ingredientes_receta > 0)

    categorias_productos = Categoria.objects.all().order_by('nombre')

    for nombre_base in TipoEnvase.TIPOS_BASE:
        TipoEnvase.objects.get_or_create(nombre__iexact=nombre_base, defaults={'nombre': nombre_base})
    tipos_envase = TipoEnvase.objects.all().order_by('nombre')

    dias_semana = [
        ('L', 'Lunes'),
        ('M', 'Martes'),
        ('X', 'Miércoles'),
        ('J', 'Jueves'),
        ('V', 'Viernes'),
        ('S', 'Sábado'),
        ('D', 'Domingo'),
    ]

    contexto = {
        'insumos': insumos,
        'siguiente_id': siguiente_id,
        'todos_los_productos': todos_los_productos,
        'categorias_productos': categorias_productos,
        'proveedores': proveedores,
        'proveedores_activos': Proveedor.objects.filter(activo=True).order_by('nombre_proveedor'),
        'dias_semana': dias_semana,
        'unidades_medida': Insumo.UNIDADES_MEDIDA,
        # Sugerencias para "Tipo de envase": las de siempre y las que ya se usaron (se puede escribir otra)
        'tipos_envase': tipos_envase,
        'tipos_insumo': Insumo.TIPOS_INSUMO,
        'tipos_proveedor': Proveedor.TIPOS_PROVEEDOR,
    }
    return render(request, 'core/tabla_crud_insumos.html', contexto)

def _activar_o_leer_vista_previa(request):
    """Permite solo al administrador activar o mantener el modo vista previa en sesión."""
    if not (request.user.is_authenticated and getattr(request.user, 'es_administrador', False)):
        return False
    if request.GET.get('preview') == '1':
        request.session['admin_preview'] = True
    return bool(request.session.get('admin_preview', False))


# --- Insumos y sus envases (agregar insumo, "+ Envase" y editar) ---
# Un insumo es el material (Huevo blanco grande, medido en un.) y su stock está repartido en envases:
# cada saco, caja, bandeja o bidón con lo que le queda (EnvaseInsumo). "Agregar insumo" crea el
# material con su primer envase, así que el stock parte con lo que trae ese envase; "+ Envase" suma los
# que van llegando y una merma se descuenta del envase elegido. El código lo asigna el sistema.

TOPE_CONTENIDO_INSUMO = Decimal('1000000')       # Insumo.kilos_por_saco: 8 dígitos con 2 decimales
TOPE_PRECIO_ENVASE = Decimal('100000000')        # precios: 10 dígitos con 2 decimales
LARGO_TIPO_ENVASE = 60                           # EnvaseInsumo.tipo
MAXIMO_ENVASES_POR_INGRESO = 100


class InsumoInvalido(Exception):
    """Los datos del formulario de insumo no sirven; el mensaje es para el administrador."""


def _siguiente_codigo_insumo():
    """Siguiente código correlativo (NI001, NI002...): el mayor número usado + 1, aunque pase de NI999."""
    usados = Insumo.objects.filter(codigo__regex=r'^NI[0-9]+$').values_list('codigo', flat=True)
    return f'NI{max((int(codigo[2:]) for codigo in usados), default=0) + 1:03d}'


def _decimal_o_none(valor):
    """'12,5' o '12.5' -> Decimal('12.5'); vacío o inválido -> None."""
    try:
        numero = Decimal(str(valor or '').strip().replace(',', '.'))
    except InvalidOperation:
        return None
    return numero if numero.is_finite() else None


def _cantidad_con_unidad(cantidad, unidad):
    """Decimal('47.70'), 'L' -> '47,7 L'; Decimal('550.00'), 'un.' -> '550 un.'"""
    return f"{format(cantidad.normalize(), 'f').replace('.', ',')} {unidad}"


def _con_punto(frase):
    """Cierra la frase con punto, sin duplicarlo cuando termina en "un."."""
    return frase if frase.endswith('.') else frase + '.'


def _leer_precio_envase(precio_raw, valor_defecto='0.00'):
    precio = normalizar_precio(precio_raw, valor_defecto=valor_defecto)
    if precio <= 0:
        raise InsumoInvalido('El precio total del envase debe ser mayor a $ 0.')
    if precio >= TOPE_PRECIO_ENVASE:
        raise InsumoInvalido('El precio del envase debe ser menor a $100.000.000.')
    return precio


def _proveedor_elegido(post):
    return Proveedor.objects.filter(pk=_entero_o_none(post.get('proveedor_id')), activo=True).first()


def _datos_envase(post, unidad):
    """Valida el envase del formulario: tipo, cuánto trae, precio y proveedor. Lanza InsumoInvalido."""
    tipo = ' '.join(post.get('tipo_envase', '').split())
    if not tipo:
        raise InsumoInvalido('Indica el tipo de envase: caja, bandeja de 12, bidón, saco...')
    if len(tipo) > LARGO_TIPO_ENVASE:
        raise InsumoInvalido(f'El tipo de envase puede tener hasta {LARGO_TIPO_ENVASE} caracteres.')

    contenido = _decimal_o_none(post.get('kilos_por_saco'))
    if contenido is None or contenido <= 0:
        raise InsumoInvalido('Indica cuánto trae el envase (por ejemplo 180 un., 20 L o 25 kg).')
    if contenido >= TOPE_CONTENIDO_INSUMO:
        raise InsumoInvalido('La cantidad del envase es demasiado grande: revisa que esté bien escrita.')
    if unidad == 'un.' and contenido != contenido.to_integral_value():
        raise InsumoInvalido('En unidades (un.) la cantidad va entera: no puede haber medio huevo.')

    return {
        'tipo': tipo,
        'contenido': contenido.quantize(Decimal('0.01')),
        'precio': _leer_precio_envase(post.get('precio_saco', 0)),
        'proveedor': _proveedor_elegido(post),
    }


def _registrar_precio(insumo, proveedor, precio_anterior, origen):
    """Deja en el historial de precios el cambio del precio de referencia del envase."""
    variacion = Decimal('0.00')
    if precio_anterior > 0:
        variacion = ((insumo.precio_saco - precio_anterior) / precio_anterior) * Decimal('100.0')
        variacion = max(Decimal('-999.99'), min(Decimal('999.99'), round(variacion, 2)))

    HistorialPrecioInsumo.objects.create(
        insumo=insumo,
        proveedor=proveedor,
        precio_saco=insumo.precio_saco,
        precio_anterior=precio_anterior,
        variacion_porcentaje=variacion,
        origen_cambio=origen,
    )

def _normalizar_texto_clave(texto):
    """Normaliza espacios, mayúsculas y tildes para comparar nombres y tipos de envase."""
    limpio = ' '.join(str(texto or '').split())
    return _sin_tildes(limpio)


def _existe_insumo_identico(nombre, unidad, contenido, tipo_envase, proveedor, excluir_pk=None):
    """
    Retorna el Insumo existente si ya hay otro con idénticas características:
    mismo nombre, misma unidad, misma cantidad por envase, mismo tipo de envase y mismo proveedor.
    """
    nombre_norm = _normalizar_texto_clave(nombre)
    tipo_norm = _normalizar_texto_clave(tipo_envase)
    prov_norm = _normalizar_texto_clave(proveedor.nombre_proveedor if proveedor else '')

    candidatos = Insumo.objects.filter(
        unidad_medida=unidad,
        kilos_por_saco=contenido,
    )
    if excluir_pk is not None:
        candidatos = candidatos.exclude(pk=excluir_pk)

    for existente in candidatos:
        if _normalizar_texto_clave(existente.nombre) != nombre_norm:
            continue
        if _normalizar_texto_clave(existente.proveedor_nombre) != prov_norm:
            continue
        ultimo_envase = existente.envases.order_by('-fecha_ingreso', '-pk').first()
        tipo_existente = ultimo_envase.tipo if ultimo_envase else ''
        if _normalizar_texto_clave(tipo_existente) == tipo_norm:
            return existente
    return None


@admin_required
@require_POST
def crear_insumo(request):
    nombre = request.POST.get('nombre', '').strip()
    unidad = request.POST.get('unidad_medida', '')
    tipo_insumo = request.POST.get('tipo_insumo', 'HARINA').strip()
    if tipo_insumo not in dict(Insumo.TIPOS_INSUMO):
        tipo_insumo = 'HARINA'

    max_len_nombre = Insumo._meta.get_field('nombre').max_length or 100
    try:
        if not nombre:
            raise InsumoInvalido('El nombre del insumo es obligatorio.')
        if len(nombre) > max_len_nombre:
            raise InsumoInvalido(f'El nombre del insumo no puede superar los {max_len_nombre} caracteres.')
        if unidad not in dict(Insumo.UNIDADES_MEDIDA):
            raise InsumoInvalido('Selecciona la unidad de medida: kg, L o un.')
        envase = _datos_envase(request.POST, unidad)

        # 1. Validar cantidad inicial de envases/displays (por defecto 1 si no se envía)
        raw_cant_envases = request.POST.get('cantidad_envases', '').strip()
        if not raw_cant_envases:
            cantidad_envases = 1
        else:
            cantidad_envases = _entero_o_none(raw_cant_envases)
            if cantidad_envases is None or not (1 <= cantidad_envases <= MAXIMO_ENVASES_POR_INGRESO):
                raise InsumoInvalido(
                    f'La cantidad inicial de envases debe ser un número entero entre 1 y {MAXIMO_ENVASES_POR_INGRESO}.'
                )

        stock_minimo = _decimal_o_none(request.POST.get('stock_minimo'))
        if stock_minimo is None:
            stock_minimo = Decimal('5.00')
        elif stock_minimo < 0 or stock_minimo >= TOPE_CONTENIDO_INSUMO:
            raise InsumoInvalido('El stock mínimo debe ser mayor o igual a 0.')
        if unidad == 'un.' and stock_minimo != stock_minimo.to_integral_value():
            raise InsumoInvalido('En unidades (un.) el stock mínimo debe ser un número entero.')
    except InsumoInvalido as motivo:
        messages.error(request, str(motivo))
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    proveedor = envase['proveedor']
    duplicado = _existe_insumo_identico(
        nombre=nombre,
        unidad=unidad,
        contenido=envase['contenido'],
        tipo_envase=envase['tipo'],
        proveedor=proveedor,
    )
    if duplicado is not None:
        messages.error(
            request,
            f'El insumo "{duplicado.nombre}" ({duplicado.codigo}) ya existe con las mismas características '
            f'({envase["tipo"]} de {_cantidad_con_unidad(envase["contenido"], duplicado.unidad)}'
            f'{f", proveedor {proveedor.nombre_proveedor}" if proveedor else ""}). '
            f'Si llegaron más unidades, usa "+ Envase" en la tabla.'
        )
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    # El código lo asigna el sistema. Si otro administrador guardó un insumo en el mismo instante
    # y se llevó ese código (es único), se reintenta con el siguiente.
    insumo_nuevo = None
    for _ in range(3):
        try:
            with transaction.atomic():
                insumo_nuevo = Insumo.objects.create(
                    codigo=_siguiente_codigo_insumo(),
                    nombre=nombre,
                    unidad_medida=unidad,
                    tipo_insumo=tipo_insumo,
                    kilos_por_saco=envase['contenido'],
                    stock_minimo=stock_minimo.quantize(Decimal('0.01')),
                    precio_saco=envase['precio'],
                    proveedor_nombre=proveedor.nombre_proveedor if proveedor else '',
                )
                # 2. Crear la cantidad inicial de envases indicada en el formulario
                EnvaseInsumo.objects.bulk_create([
                    EnvaseInsumo(
                        insumo=insumo_nuevo,
                        tipo=envase['tipo'],
                        contenido=envase['contenido'],
                        restante=envase['contenido'],
                        precio=envase['precio'],
                        proveedor=proveedor,
                    )
                    for _ in range(cantidad_envases)
                ])
                insumo_nuevo.actualizar_stock()
            break
        except IntegrityError:
            insumo_nuevo = None
    if insumo_nuevo is None:
        messages.error(request, 'No se pudo asignar un código al insumo. Inténtalo de nuevo.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    if insumo_nuevo.precio_saco > 0:
        _registrar_precio(insumo_nuevo, proveedor, Decimal('0'), 'Precio Inicial de Creación')

    # 3. Mensaje de confirmación adaptado según si fue 1 o varios envases
    contenido = _cantidad_con_unidad(envase['contenido'], insumo_nuevo.unidad)
    if cantidad_envases == 1:
        detalle_ingreso = f'su primer envase: {envase["tipo"]} de {contenido}'
    else:
        detalle_ingreso = f'{cantidad_envases} × {envase["tipo"]} de {contenido}'

    messages.success(request, _con_punto(
        f'Insumo "{insumo_nuevo.nombre}" ({insumo_nuevo.codigo}) agregado con {detalle_ingreso}'
    ))
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')


@admin_required
@require_POST
def agregar_envase(request, pk):
    """
    "+ Envase": llegaron más envases de un insumo; solo se indica cuántos. El tipo, lo que trae cada
    uno, el precio y el proveedor son los del insumo (si cambiaron, se actualizan antes en "Editar").
    Otra presentación (una bandeja de 12 en vez de la caja de 180) se agrega como otro insumo.
    """
    cuantos = _entero_o_none(request.POST.get('cantidad_envases'))
    if not cuantos or not 1 <= cuantos <= MAXIMO_ENVASES_POR_INGRESO:
        messages.error(request, f'Indica cuántos envases llegaron (de 1 a {MAXIMO_ENVASES_POR_INGRESO}).')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    with transaction.atomic():
        insumo = get_object_or_404(Insumo.objects.select_for_update(), pk=pk)
        ultimo = insumo.envases.order_by('-fecha_ingreso', '-pk').first()
        tipo = ultimo.tipo if ultimo else (insumo.envase_referencia or 'envase')
        proveedor = Proveedor.objects.filter(nombre_proveedor=insumo.proveedor_nombre).first() if insumo.proveedor_nombre else None
        EnvaseInsumo.objects.bulk_create([
            EnvaseInsumo(
                insumo=insumo, tipo=tipo, contenido=insumo.kilos_por_saco, restante=insumo.kilos_por_saco,
                precio=insumo.precio_saco, proveedor=proveedor,
            )
            for _ in range(cuantos)
        ])
        insumo.actualizar_stock()

    contenido = _cantidad_con_unidad(insumo.kilos_por_saco, insumo.unidad)
    stock = _cantidad_con_unidad(insumo.total_kg, insumo.unidad)
    messages.success(request, _con_punto(
        f'Se agregaron {cuantos} × {tipo} de {contenido} a "{insumo.nombre}". Stock total: {stock}'
    ))
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')


@admin_required
@require_POST
def editar_insumo(request, pk):
    """Edita el material: nombre, precio de referencia del envase y proveedor. El código, la unidad y
    el stock no se editan aquí: el stock está en sus envases ("+ Envase" suma, "Merma" descuenta)."""
    insumo = get_object_or_404(Insumo, pk=pk)
    precio_anterior = insumo.precio_saco
    tipo_insumo = request.POST.get('tipo_insumo', insumo.tipo_insumo).strip()
    if tipo_insumo in dict(Insumo.TIPOS_INSUMO):
        insumo.tipo_insumo = tipo_insumo

    nombre = request.POST.get('nombre', '').strip()
    max_len_nombre = Insumo._meta.get_field('nombre').max_length or 100
    try:
        if not nombre:
            raise InsumoInvalido('El nombre del insumo es obligatorio.')
        if len(nombre) > max_len_nombre:
            raise InsumoInvalido(f'El nombre del insumo no puede superar los {max_len_nombre} caracteres.')
        precio_saco = _leer_precio_envase(request.POST.get('precio_saco'), valor_defecto=insumo.precio_saco)

        raw_stock_min = request.POST.get('stock_minimo')
        if raw_stock_min is not None and str(raw_stock_min).strip() != '':
            stock_minimo = _decimal_o_none(raw_stock_min)
            if stock_minimo is None or stock_minimo < 0 or stock_minimo >= TOPE_CONTENIDO_INSUMO:
                raise InsumoInvalido('El stock mínimo debe ser mayor o igual a 0.')
            if insumo.unidad_medida == 'un.' and stock_minimo != stock_minimo.to_integral_value():
                raise InsumoInvalido('En unidades (un.) el stock mínimo debe ser un número entero.')
            insumo.stock_minimo = stock_minimo.quantize(Decimal('0.01'))
    except InsumoInvalido as motivo:
        messages.error(request, str(motivo))
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    raw_proveedor_id = request.POST.get('proveedor_id', '').strip()
    if raw_proveedor_id == '__mantener__':
        proveedor = Proveedor.objects.filter(nombre_proveedor=insumo.proveedor_nombre).first()
        nuevo_nombre_proveedor = insumo.proveedor_nombre
    else:
        proveedor = _proveedor_elegido(request.POST)
        nuevo_nombre_proveedor = proveedor.nombre_proveedor if proveedor else ''

    ultimo_envase = insumo.envases.order_by('-fecha_ingreso', '-pk').first()
    tipo_actual = ultimo_envase.tipo if ultimo_envase else 'envase'
    duplicado = _existe_insumo_identico(
        nombre=nombre,
        unidad=insumo.unidad_medida,
        contenido=insumo.kilos_por_saco,
        tipo_envase=tipo_actual,
        proveedor=proveedor,
        excluir_pk=insumo.pk,
    )
    if duplicado is not None:
        messages.error(
            request,
            f'Ya existe otro insumo "{duplicado.nombre}" ({duplicado.codigo}) con esas mismas características.'
        )
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    with transaction.atomic():
        insumo.nombre = nombre
        insumo.precio_saco = precio_saco
        insumo.proveedor_nombre = nuevo_nombre_proveedor
        insumo.save()

        if ultimo_envase:
            ultimo_envase.precio = precio_saco
            ultimo_envase.proveedor = proveedor
            ultimo_envase.save(update_fields=['precio', 'proveedor'])

        if precio_anterior != precio_saco:
            _registrar_precio(insumo, proveedor, precio_anterior, 'Actualización Manual (CRUD Insumos)')

    messages.success(request, f'Insumo "{insumo.nombre}" ({insumo.codigo}) actualizado correctamente.')
    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')


@admin_required
@require_POST
def eliminar_insumo(request, pk):
    insumo = get_object_or_404(Insumo, pk=pk)
    nombre = insumo.nombre
    codigo = insumo.codigo
    try:
        insumo.delete()
    except ProtectedError:
        messages.error(
            request,
            f'No se puede eliminar "{nombre}" ({codigo}) porque está asociado a recetas u órdenes de compra registradas.'
        )
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    messages.warning(request, f'El insumo "{nombre}" ({codigo}) ha sido eliminado.')
    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')


@admin_required
@require_POST
def crear_tipo_envase(request):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    nombre = ' '.join(request.POST.get('nombre', '').split())

    if not nombre:
        if es_ajax:
            return JsonResponse({'ok': False, 'error': 'El nombre del tipo de envase es obligatorio.'}, status=400)
        messages.error(request, 'El nombre del tipo de envase es obligatorio.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    if len(nombre) > LARGO_TIPO_ENVASE:
        msg = f'El tipo de envase no puede superar los {LARGO_TIPO_ENVASE} caracteres.'
        if es_ajax:
            return JsonResponse({'ok': False, 'error': msg}, status=400)
        messages.error(request, msg)
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')

    tipo_envase, creado = TipoEnvase.objects.get_or_create(
        nombre__iexact=nombre,
        defaults={'nombre': nombre},
    )

    if es_ajax:
        return JsonResponse({
            'ok': True,
            'id': tipo_envase.pk,
            'nombre': tipo_envase.nombre,
            'creado': creado,
        })

    if creado:
        messages.success(request, f'Tipo de envase "{tipo_envase.nombre}" creado exitosamente.')
    else:
        messages.warning(request, f'El tipo de envase "{tipo_envase.nombre}" ya existía.')
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=insumos')


@admin_required
@require_POST
def eliminar_tipo_envase(request, pk):
    tipo_envase = get_object_or_404(TipoEnvase, pk=pk)

    en_uso = EnvaseInsumo.objects.filter(tipo__iexact=tipo_envase.nombre).count()
    if en_uso > 0:
        return JsonResponse({
            'ok': False,
            'error': f'No se puede eliminar "{tipo_envase.nombre}" porque está asociado a {en_uso} envase(s) en inventario.'
        }, status=400)

    nombre = tipo_envase.nombre
    tipo_envase.delete()
    return JsonResponse({
        'ok': True,
        'id': pk,
        'nombre': nombre,
    })


def _hora_o_none(texto):
    for formato in ('%H:%M', '%H:%M:%S'):
        try:
            return datetime.strptime((texto or '').strip(), formato).time()
        except ValueError:
            continue
    return None


def _dias_del_formulario(request, campo):
    indices = (_entero_o_none(v) for v in request.POST.getlist(campo))
    return {i for i in indices if i is not None and 0 <= i <= 6}


class DisponibilidadInvalida(Exception):
    pass


def _disponibilidad_del_formulario(request):
    modo = request.POST.get('disponibilidad', 'mantener')
    if modo == 'todo_el_dia':
        return ('todo_el_dia',)
    if modo != 'horario':
        return ('mantener',)

    nombre = request.POST.get('turno_nombre', '').strip()[:50]
    desde = _hora_o_none(request.POST.get('turno_desde'))
    hasta = _hora_o_none(request.POST.get('turno_hasta'))
    if desde is None or hasta is None:
        raise DisponibilidadInvalida('Indica la hora desde y hasta.')

    dias = _dias_del_formulario(request, 'turno_dias')
    dias_por_campo = {campo: (i in dias) for i, campo in enumerate(Turno.CAMPOS_DIAS)}
    try:
        Turno(nombre=nombre, hora_inicio=desde, hora_fin=hasta, **dias_por_campo).clean()
    except ValidationError as error:
        raise DisponibilidadInvalida(error.messages[0])

    _turno_igual(nombre, desde, hasta, dias_por_campo)
    return ('horario', nombre, desde, hasta, dias_por_campo)


def _turno_igual(nombre, desde, hasta, dias_por_campo):
    iguales = Turno.objects.filter(hora_inicio=desde, hora_fin=hasta, **dias_por_campo)
    if nombre:
        iguales = iguales.filter(nombre__iexact=nombre)

    activo = iguales.filter(activo=True).first()
    if activo is not None:
        return activo
    sin_uso = iguales.filter(activo=False).annotate(usos=Count('productos')).filter(usos=0).first()
    if sin_uso is not None:
        return sin_uso

    if nombre:
        existente = Turno.objects.filter(nombre__iexact=nombre).first()
        if existente is not None and not existente.activo:
            raise DisponibilidadInvalida(
                f'Ya existe un turno desactivado llamado "{nombre}" que usan otros productos. '
                'Actívalo en /admin/ o usa otro nombre.'
            )
        if existente is not None:
            raise DisponibilidadInvalida(
                f'Ya existe un turno llamado "{nombre}" con otro horario o días. '
                'Usa otro nombre o déjalo en blanco.'
            )
    return None


def _aplicar_disponibilidad(producto, plan):
    modo = plan[0]
    if modo == 'todo_el_dia':
        producto.turnos.clear()
        return
    if modo != 'horario':
        return

    _, nombre, desde, hasta, dias_por_campo = plan
    turno = _turno_igual(nombre, desde, hasta, dias_por_campo)
    if turno is None:
        candidato = Turno(nombre=nombre, hora_inicio=desde, hora_fin=hasta, **dias_por_campo)
        base = nombre or f'{candidato.horario_texto} ({candidato.dias_texto})'[:50]
        candidato.nombre = base
        sufijo = 2
        while Turno.objects.filter(nombre__iexact=candidato.nombre).exists():
            candidato.nombre = f'{base[:45]} #{sufijo}'
            sufijo += 1
        try:
            with transaction.atomic():
                candidato.save()
        except IntegrityError:
            raise DisponibilidadInvalida(
                'Otro administrador creó un turno con ese nombre al mismo tiempo. Intenta de nuevo.'
            )
        turno = candidato

    if not turno.activo:
        turno.activo = True
        turno.save(update_fields=['activo'])
    producto.turnos.set([turno])


EXTENSIONES_IMAGEN_PRODUCTO = {'.png', '.jpg', '.jpeg', '.webp'}
MIMES_IMAGEN_PRODUCTO = {'image/png', 'image/jpeg', 'image/webp'}
MAX_TAMANO_IMAGEN_PRODUCTO = 5 * 1024 * 1024  # 5 MB

class ImagenProductoInvalida(ValueError):
    pass

def _guardar_imagen_producto(imagen_archivo):
    """Valida extensión, MIME y tamaño (máx. 5 MB), guarda en media/productos/ y retorna la URL pública."""
    nombre_original = getattr(imagen_archivo, 'name', '') or ''
    extension = os.path.splitext(nombre_original)[1].lower()
    content_type = (getattr(imagen_archivo, 'content_type', '') or '').lower()
    tamano = getattr(imagen_archivo, 'size', 0) or 0

    if extension not in EXTENSIONES_IMAGEN_PRODUCTO or (content_type and content_type not in MIMES_IMAGEN_PRODUCTO):
        raise ImagenProductoInvalida('Formato de imagen no permitido. Usa archivos PNG, JPG, JPEG o WEBP.')
    if tamano > MAX_TAMANO_IMAGEN_PRODUCTO:
        raise ImagenProductoInvalida('La imagen supera el tamaño máximo permitido de 5 MB.')

    ruta_productos = os.path.join(settings.MEDIA_ROOT, 'productos')
    os.makedirs(ruta_productos, exist_ok=True)
    fs = FileSystemStorage(
        location=ruta_productos,
        base_url=f"{settings.MEDIA_URL}productos/"
    )
    nombre_guardado = fs.save(imagen_archivo.name, imagen_archivo)
    return fs.url(nombre_guardado)

def _validar_imagen_url_producto(url):
    if not url:
        return ''
    max_len = Producto._meta.get_field('imagen_url').max_length or 255
    if len(url) > max_len:
        raise ImagenProductoInvalida(f'La URL de la imagen no puede superar los {max_len} caracteres.')
    if not url.startswith(('http://', 'https://', '/')):
        raise ImagenProductoInvalida('La URL de la imagen debe comenzar con http://, https:// o /.')
    return url


@admin_required
@require_POST
def crear_producto(request):
    nombre = request.POST.get('nombre', '').strip()
    categoria_id = request.POST.get('categoria_id')
    precio = normalizar_precio(request.POST.get('precio', 0))
    stock = request.POST.get('stock', 0)
    stock_critico = request.POST.get('stock_critico', 10)
    unidad_medida = request.POST.get('unidad_medida', 'unid')
    descripcion = request.POST.get('descripcion', '').strip()
    imagen_archivo = request.FILES.get('imagen_archivo')
    imagen_url = request.POST.get('imagen_url', '').strip()

    if not nombre or not categoria_id:
        messages.error(request, 'El nombre y la categoría del producto son obligatorios.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    max_len_prod = Producto._meta.get_field('nombre').max_length or 100
    if len(nombre) > max_len_prod:
        messages.error(request, f'El nombre del producto no puede superar los {max_len_prod} caracteres.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if precio <= 0:
        messages.error(request, 'El precio de venta debe ser mayor a $ 0.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if precio >= TOPE_PRECIO_ENVASE:
        messages.error(request, 'El precio de venta debe ser menor a $100.000.000.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    unidades_validas = set(dict(Producto.UNIDADES_MEDIDA).keys()) if hasattr(Producto, 'UNIDADES_MEDIDA') else {'unid', 'kg'}
    if unidad_medida not in unidades_validas:
        messages.error(request, 'Selecciona una unidad de medida válida.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    categoria = get_object_or_404(Categoria, pk=categoria_id)

    try:
        stock = int(stock)
    except (ValueError, TypeError):
        stock = 0

    try:
        stock_critico = int(stock_critico)
    except (ValueError, TypeError):
        stock_critico = 10

    if not (1 <= stock <= 1000000):
        messages.error(request, 'El stock inicial del producto debe estar entre 1 y 1.000.000.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if not (1 <= stock_critico <= 1000000):
        messages.error(request, 'El stock crítico del producto debe estar entre 1 y 1.000.000.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    try:
        disponibilidad = _disponibilidad_del_formulario(request)
    except DisponibilidadInvalida as error:
        messages.error(request, f'Disponibilidad: {error} No se creó el producto.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    nueva_imagen_subida = False
    advertencia_imagen = None

    try:
        if imagen_archivo:
            imagen_url = _guardar_imagen_producto(imagen_archivo)
            nueva_imagen_subida = True
        else:
            imagen_url = _validar_imagen_url_producto(imagen_url)
    except ImagenProductoInvalida as error:
        # Se crea el producto sin imagen y se guarda el motivo para avisar al final
        imagen_url = ''
        advertencia_imagen = str(error)

    try:
        with transaction.atomic():
            producto = Producto.objects.create(
                nombre=nombre,
                categoria=categoria,
                precio=precio,
                stock=stock,
                stock_critico=stock_critico,
                unidad_medida=unidad_medida,
                descripcion=descripcion,
                imagen_url=imagen_url,
                activo=True
            )
            _aplicar_disponibilidad(producto, disponibilidad)
    except DisponibilidadInvalida as error:
        if nueva_imagen_subida:
            _eliminar_archivo_imagen_producto(imagen_url)
        messages.error(request, f'Disponibilidad: {error} No se creó el producto.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if advertencia_imagen:
        messages.warning(
            request,
            f'Producto "{nombre}" creado con éxito, pero la imagen no se pudo subir: {advertencia_imagen}'
        )
    else:
        messages.success(request, f'Producto "{nombre}" agregado exitosamente al catálogo.')

    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

def _eliminar_archivo_imagen_producto(url):
    """Elimina un archivo local en media/productos/ si ningún otro producto lo utiliza."""
    prefijo = f"{settings.MEDIA_URL}productos/"
    if not url or not url.startswith(prefijo):
        return
    if Producto.objects.filter(imagen_url=url).exists():
        return
    nombre_relativo = url[len(prefijo):]
    ruta_productos = os.path.abspath(os.path.join(settings.MEDIA_ROOT, 'productos'))
    ruta_archivo = os.path.abspath(os.path.join(ruta_productos, nombre_relativo))
    if os.path.commonpath([ruta_productos, ruta_archivo]) != ruta_productos:
        return
    try:
        if os.path.isfile(ruta_archivo):
            os.remove(ruta_archivo)
    except OSError:
        pass


@admin_required
@require_POST
def editar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)

    nombre = request.POST.get('nombre', '').strip()
    categoria_id = request.POST.get('categoria_id')
    precio = normalizar_precio(
        request.POST.get('precio'),
        valor_defecto=producto.precio
    )
    stock_critico = request.POST.get('stock_critico', producto.stock_critico)
    unidad_medida = request.POST.get('unidad_medida', producto.unidad_medida)
    descripcion = request.POST.get('descripcion', '').strip()
    imagen_archivo = request.FILES.get('imagen_archivo')
    imagen_url = request.POST.get('imagen_url', '').strip()

    if not nombre:
        messages.error(request, 'El nombre del producto no puede quedar vacío.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    max_len_prod = Producto._meta.get_field('nombre').max_length or 100
    if len(nombre) > max_len_prod:
        messages.error(request, f'El nombre del producto no puede superar los {max_len_prod} caracteres.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if precio <= 0:
        messages.error(request, 'El precio de venta debe ser mayor a $ 0.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if precio >= TOPE_PRECIO_ENVASE:
        messages.error(request, 'El precio de venta debe ser menor a $100.000.000.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    unidades_validas = set(dict(Producto.UNIDADES_MEDIDA).keys()) if hasattr(Producto, 'UNIDADES_MEDIDA') else {'unid', 'kg'}
    if unidad_medida not in unidades_validas:
        messages.error(request, 'Selecciona una unidad de medida válida.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    try:
        disponibilidad = _disponibilidad_del_formulario(request)
    except DisponibilidadInvalida as error:
        messages.error(request, f'Disponibilidad: {error} No se guardó ningún cambio.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if categoria_id:
        producto.categoria = get_object_or_404(Categoria, pk=categoria_id)

    try:
        stock_critico_int = int(stock_critico)
    except (ValueError, TypeError):
        messages.error(request, 'El stock crítico debe ser un número entero válido.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if not (1 <= stock_critico_int <= 1000000):
        messages.error(request, 'El stock crítico del producto debe estar entre 1 y 1.000.000.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    imagen_anterior = producto.imagen_url or ''
    nueva_imagen_subida = False
    advertencia_imagen = None

    try:
        if imagen_archivo:
            imagen_url = _guardar_imagen_producto(imagen_archivo)
            nueva_imagen_subida = True
        else:
            imagen_url = _validar_imagen_url_producto(imagen_url)
    except ImagenProductoInvalida as error:
        # Se conserva la imagen que ya tenía el producto y se guarda el motivo para avisar al final
        imagen_url = imagen_anterior
        advertencia_imagen = str(error)

    producto.stock_critico = stock_critico_int
    producto.nombre = nombre
    producto.precio = precio
    producto.unidad_medida = unidad_medida
    producto.descripcion = descripcion
    producto.imagen_url = imagen_url

    try:
        with transaction.atomic():
            producto.save()
            _aplicar_disponibilidad(producto, disponibilidad)
    except DisponibilidadInvalida as error:
        if nueva_imagen_subida:
            _eliminar_archivo_imagen_producto(imagen_url)
        messages.error(request, f'Disponibilidad: {error} No se guardó ningún cambio.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    if imagen_anterior and imagen_anterior != producto.imagen_url:
        _eliminar_archivo_imagen_producto(imagen_anterior)

    if advertencia_imagen:
        messages.warning(
            request,
            f'Producto "{producto.nombre}" actualizado correctamente, pero la imagen no se pudo subir: {advertencia_imagen}'
        )
    else:
        messages.success(request, f'Producto "{producto.nombre}" actualizado correctamente.')

    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')


@admin_required
@require_POST
def registrar_produccion(request, pk):
    """
    "+ Hornada": suma lo horneado al stock del producto y, si tiene receta, descuenta sus insumos de
    los envases (el que está en uso primero). Si a un insumo le quedaba menos de lo que pedía, se usa
    lo que había y la diferencia queda como déficit; si alguno está en cero, no se registra.
    Reglas en core/recetas.py.
    """
    get_object_or_404(Producto, pk=pk)
    cantidad = _entero_o_none(request.POST.get('cantidad', 0))
    try:
        produccion, consumos = recetas_productos.registrar_hornada(pk, cantidad, request.user)
    except recetas_productos.ProduccionInvalida as motivo:
        messages.error(request, str(motivo))
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    producto = produccion.producto
    unidad = recetas_productos.base(producto)
    mensaje = f'¡Hornada registrada! Se sumaron +{cantidad} {unidad} a "{producto.nombre}". Stock actualizado: {producto.stock}.'
    if consumos:
        descontado = '; '.join(
            f'{c.nombre_insumo} {recetas_productos.numero(c.cantidad_usada)} {c.unidad}' for c in consumos
        )
        mensaje += f' Insumos descontados: {descontado}.'
    else:
        mensaje += ' El producto no tiene receta: no se descontaron insumos.'
    messages.success(request, mensaje)
    for consumo in consumos:
        if consumo.faltante > 0:
            messages.warning(
                request,
                f'Se usó todo lo que quedaba de {consumo.nombre_insumo} ({recetas_productos.numero(consumo.cantidad_usada)} '
                f'{consumo.unidad}): según la receta faltaron {recetas_productos.numero(consumo.faltante)} {consumo.unidad}. '
                f'Quedó registrado en el déficit de insumos.'
            )
    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')


@admin_required
@require_http_methods(['GET', 'POST'])
def receta_producto(request, pk):
    """
    Receta de un producto (HU-EP003-003): los insumos que lleva por 1 unidad o por 1 kg (según cómo se
    vende), con su costo de elaboración y el margen sobre el precio sin IVA. Los cambios se guardan uno
    a uno (agregar, cambiar una cantidad, quitar) y el costo se recalcula. Reglas en core/recetas.py.
    """
    producto = get_object_or_404(Producto, pk=pk)
    url_receta = reverse('receta_producto', args=[producto.pk])
    if request.method == 'POST':
        accion = request.POST.get('accion')
        ingrediente = IngredienteReceta.objects.select_related('insumo').filter(
            pk=_entero_o_none(request.POST.get('ingrediente_id')), receta__producto=producto,
        ).first()
        try:
            if accion == 'agregar':
                nuevo = recetas_productos.agregar_ingrediente(producto, _entero_o_none(request.POST.get('insumo_id')),
                                                              request.POST.get('cantidad'))
                messages.success(request, f'{nuevo.insumo.nombre} agregado a la receta.')
            elif accion == 'cambiar' and ingrediente:
                recetas_productos.cambiar_cantidad(ingrediente, request.POST.get('cantidad'))
                messages.success(request, f'Cantidad de {ingrediente.insumo.nombre} actualizada: el costo se recalculó.')
            elif accion == 'quitar' and ingrediente:
                ingrediente.delete()
                messages.success(request, f'{ingrediente.insumo.nombre} se quitó de la receta.')
            else:
                messages.error(request, 'No se encontró el insumo de la receta.')
            verificar_y_generar_alertas_stock(request)  # <-- Aquí: evalúa el margen tras cualquier cambio válido en la receta
        except recetas_productos.RecetaInvalida as motivo:
            messages.error(request, str(motivo))
        return redirect(url_receta)

    detalle = recetas_productos.detalle_costo(producto)
    en_receta = {linea['insumo'].pk for linea in detalle['lineas']}
    insumos = [
        {'insumo': insumo, 'unidad_ingreso': recetas_productos.unidad_de_ingreso(insumo)}
        for insumo in Insumo.objects.order_by('nombre') if insumo.pk not in en_receta
    ]
    contexto = {
        'producto': producto,
        'texto_base': recetas_productos.texto_base(producto),
        'base': recetas_productos.base(producto),
        'detalle': detalle,
        'insumos': insumos,
    }
    return render(request, 'core/receta_producto.html', contexto)


@admin_required
@require_GET
def deficit_insumos(request):
    """
    Déficit de insumos: las hornadas en que un insumo no alcanzó y se usó lo que quedaba. Sirve para
    planificar compras y revisar recetas. Por defecto, los últimos 30 días.
    """
    filtros = mermas_inventario.leer_filtros(request.GET)
    insumo_id = _entero_o_none(request.GET.get('insumo_id'))
    inicio = timezone.make_aware(datetime.combine(filtros['desde'], datetime.min.time()))
    fin = timezone.make_aware(datetime.combine(filtros['hasta'] + timedelta(days=1), datetime.min.time()))
    registros = (
        ConsumoProduccion.objects.filter(faltante__gt=0, produccion__fecha_produccion__gte=inicio,
                                         produccion__fecha_produccion__lt=fin)
        .select_related('produccion__producto', 'produccion__responsable')
        .order_by('-produccion__fecha_produccion', 'pk')
    )
    if insumo_id:
        registros = registros.filter(insumo_id=insumo_id)
    registros = list(registros)
    contexto = {
        'registros': registros,
        'resumen': recetas_productos.deficit(registros),
        'filtros': filtros,
        'insumo_id': insumo_id,
        'insumos': Insumo.objects.order_by('nombre'),
    }
    return render(request, 'core/deficit_insumos.html', contexto)


@admin_required
@require_http_methods(['GET', 'POST'])
def gestion_mermas(request):
    """
    Mermas (HU-EP002-008): el administrador registra lo que se perdió sin venderse (vencido, quemado,
    roto, sobrante...). Se descuenta del stock y queda en el historial de pérdidas, que se filtra por
    fecha, motivo y tipo. Reglas en core/mermas.py.
    """
    error = None
    item = mermas_inventario.item_preseleccionado(request.GET.get('item', ''))
    formulario = {'item': item, 'cantidad': '', 'motivo': '', 'detalle': ''}
    if request.method == 'POST':
        formulario = {campo: request.POST.get(campo, '') for campo in formulario}
        try:
            merma = mermas_inventario.registrar_merma(request.user, **formulario)
        except mermas_inventario.MermaInvalida as motivo:
            error = str(motivo)
        else:
            verificar_y_generar_alertas_stock(request)
            messages.success(request, mermas_inventario.texto_registrada(merma))
            return redirect('gestion_mermas')

    filtros = mermas_inventario.leer_filtros(request.GET)
    registros = mermas_inventario.historial(filtros)
    contexto = {
        'error': error,
        'formulario': formulario,
        'opciones': mermas_inventario.opciones_items(),
        'motivos': Merma.MOTIVOS,
        'tipos': Merma.TIPOS,
        'largo_detalle': mermas_inventario.LARGO_MAXIMO_DETALLE,
        'filtros': filtros,
        'registros': registros,
        'resumen': mermas_inventario.resumen(registros),
    }
    return render(request, 'core/mermas.html', contexto, status=400 if error else 200)


@admin_required
@require_POST
def inactivar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    producto.activo = False
    producto.save(update_fields=['activo'])
    messages.warning(request, f'El producto "{producto.nombre}" quedó en estado inactivo y se ocultó del catálogo y caja.')
    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

@admin_required
@require_POST
def activar_producto(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    producto.activo = True
    producto.save(update_fields=['activo'])
    messages.success(request, f'El producto "{producto.nombre}" fue activado nuevamente y vuelve a estar disponible en el catálogo y caja.')
    verificar_y_generar_alertas_stock(request)
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')


@admin_required
@require_POST
def crear_categoria(request):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    nombre = request.POST.get('nombre', '').strip()
    descripcion = request.POST.get('descripcion', '').strip()
    es_horno = request.POST.get('es_horno') == '1'

    if not nombre:
        if es_ajax:
            return JsonResponse({'ok': False, 'error': 'El nombre de la categoría es obligatorio.'}, status=400)
        messages.error(request, 'El nombre de la categoría es obligatorio.')
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    max_len_cat = Categoria._meta.get_field('nombre').max_length or 100
    if len(nombre) > max_len_cat:
        msg = f'El nombre de la categoría no puede superar los {max_len_cat} caracteres.'
        if es_ajax:
            return JsonResponse({'ok': False, 'error': msg}, status=400)
        messages.error(request, msg)
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

    categoria, creada = Categoria.objects.get_or_create(
        nombre__iexact=nombre,
        defaults={
            'nombre': nombre,
            'descripcion': descripcion,
            'es_horno': es_horno,
        }
    )

    if es_ajax:
        return JsonResponse({
            'ok': True,
            'id': categoria.pk,
            'nombre': categoria.nombre,
            'es_horno': categoria.es_horno,
            'creada': creada,
        })

    if creada:
        tipo_txt = ' (de horno / con receta)' if categoria.es_horno else ''
        messages.success(request, f'Categoría "{categoria.nombre}"{tipo_txt} creada exitosamente.')
    else:
        messages.warning(request, f'La categoría "{nombre}" ya existía en el catálogo.')

    return _redireccion_segura(request, '/panel-admin/inventario/?tab=productos')

def normalizar_rut(rut_raw):
    """
    Convierte '761234567' o '76.123.456-7' a un formato estandarizado '76.123.456-7'.
    """
    if not rut_raw:
        return ''
    
    # Conservar solo números y 'K'/'k'
    limpio = ''.join(c for c in str(rut_raw) if c.isdigit() or c.upper() == 'K').upper()
    if len(limpio) < 2:
        return limpio
    
    cuerpo = limpio[:-1]
    dv = limpio[-1]
    
    # Formatear cuerpo con puntos de miles
    try:
        cuerpo_fmt = f"{int(cuerpo):,}".replace(',', '.')
    except ValueError:
        return limpio
        
    return f"{cuerpo_fmt}-{dv}"

def validar_rut_chileno(rut_normalizado):
    """
    Valida que un RUT en formato 'XX.XXX.XXX-D' tenga un cuerpo numérico válido
    (7 a 8 dígitos) y que su dígito verificador coincida con el algoritmo Módulo 11.
    """
    if not rut_normalizado or '-' not in rut_normalizado:
        return False

    cuerpo_str, dv = rut_normalizado.rsplit('-', 1)
    cuerpo_digitos = cuerpo_str.replace('.', '')

    if not cuerpo_digitos.isdigit() or not (7 <= len(cuerpo_digitos) <= 8):
        return False

    suma = 0
    multiplicador = 2
    for digito in reversed(cuerpo_digitos):
        suma += int(digito) * multiplicador
        multiplicador = 2 if multiplicador == 7 else multiplicador + 1

    resto = 11 - (suma % 11)
    if resto == 11:
        dv_esperado = '0'
    elif resto == 10:
        dv_esperado = 'K'
    else:
        dv_esperado = str(resto)

    return dv.upper() == dv_esperado


def validar_datos_proveedor(rut, nombre, email, telefono, costo_flete, excluir_pk=None):
    """
    Valida formato y unicidad de RUT, correo electrónico, teléfono y costo de flete.
    Retorna un mensaje de error (str) si algo falla, o None si todo está correcto.
    """
    if not rut or not nombre:
        return 'El RUT y la Razón Social son obligatorios.'

    if not validar_rut_chileno(rut):
        return f'El RUT {rut} no es válido. Verifica los números y el dígito verificador.'

    qs_proveedores = Proveedor.objects.all()
    if excluir_pk is not None:
        qs_proveedores = qs_proveedores.exclude(pk=excluir_pk)

    if qs_proveedores.filter(rut=rut).exists():
        return f'Ya existe un proveedor registrado con el RUT {rut}.'

    if not email:
        return 'El correo electrónico del proveedor es obligatorio.'

    try:
        validate_email(email)
    except ValidationError:
        return 'Ingresa un correo electrónico válido (ej: contacto@molinera.cl).'

    if qs_proveedores.filter(email__iexact=email).exists():
        return f'El correo electrónico "{email}" ya está registrado en otro proveedor.'

    if not validar_telefono_chileno(telefono):
        return 'Ingresa un teléfono válido de 9 dígitos (ej: +56 9 1234 5678).'

    if qs_proveedores.filter(telefono=telefono).exists():
        return f'El teléfono "{telefono}" ya está asociado a otro proveedor.'

    if costo_flete < 0:
        return 'El costo de flete no puede ser negativo.'

    return None

def validar_telefono_chileno(telefono_normalizado):
    """Verifica que el teléfono tenga código país 56 + 9 dígitos (ej: +56 9 1234 5678)."""
    digitos = ''.join(c for c in str(telefono_normalizado or '') if c.isdigit())
    return len(digitos) == 11 and digitos.startswith('56')

def normalizar_telefono(telefono_raw):
    """
    Formatea '912345678' o '56912345678' a '+56 9 1234 5678'.
    """
    if not telefono_raw:
        return '+56 9'
    
    digitos = ''.join(c for c in str(telefono_raw) if c.isdigit())
    
    if digitos.startswith('56'):
        digitos = digitos[2:]
        
    digitos = digitos[:9]
    
    if len(digitos) == 0:
        return '+56 9'
    elif len(digitos) <= 1:
        return f'+56 {digitos}'
    elif len(digitos) <= 5:
        return f'+56 {digitos[0]} {digitos[1:]}'
    else:
        return f'+56 {digitos[0]} {digitos[1:5]} {digitos[5:]}'


def normalizar_precio(precio_raw, valor_defecto='0.00'):
    """
    Limpia cadenas como '$ 15.000', '15.000' o '$15000' y devuelve un Decimal válido.
    """
    if precio_raw is None or str(precio_raw).strip() == '':
        return Decimal(str(valor_defecto))
    
    limpio = str(precio_raw).replace('$', '').replace(' ', '').replace('.', '').strip()
    es_negativo = limpio.startswith('-')
    limpio = limpio.replace(',', '.')
    limpio = ''.join(c for c in limpio if c.isdigit() or c == '.')
    if es_negativo and limpio:
        limpio = '-' + limpio
    
    try:
        return Decimal(limpio) if limpio else Decimal(str(valor_defecto))
    except Exception:
        return Decimal(str(valor_defecto))

@admin_required
@require_POST
def eliminar_categoria(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk)

    # Regla de negocio: no eliminar categorías que tengan productos asociados
    # (Si tu ForeignKey en Producto usa related_name='productos', usa categoria.productos.count();
    #  si no tiene related_name, usa categoria.producto_set.count())
    total_productos = Producto.objects.filter(categoria=categoria).count()
    if total_productos > 0:
        return JsonResponse({
            'ok': False,
            'error': f'No se puede eliminar "{categoria.nombre}" porque tiene {total_productos} producto(s) asociado(s).'
        }, status=400)

    nombre = categoria.nombre
    categoria.delete()
    return JsonResponse({
        'ok': True,
        'id': pk,
        'nombre': nombre
    })

@admin_required
@require_POST
def crear_proveedor(request):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    rut = normalizar_rut(request.POST.get('rut', '').strip())
    nombre = request.POST.get('nombre_proveedor', '').strip()
    tipo_proveedor = request.POST.get('tipo_proveedor', 'MOLINERA').strip()
    email = request.POST.get('email', '').strip().lower()
    telefono = normalizar_telefono(request.POST.get('telefono', '').strip())
    direccion = request.POST.get('direccion', '').strip()
    costo_flete = normalizar_precio(request.POST.get('costo_flete', 0))

    if tipo_proveedor not in dict(Proveedor.TIPOS_PROVEEDOR):
        tipo_proveedor = 'MOLINERA'

    error = validar_datos_proveedor(rut, nombre, email, telefono, costo_flete)
    if error:
        if es_ajax:
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')

    proveedor = Proveedor.objects.create(
        rut=rut,
        nombre_proveedor=nombre,
        tipo_proveedor=tipo_proveedor,
        email=email,
        telefono=telefono,
        direccion=direccion,
        costo_flete=costo_flete,
        activo=True,
    )

    if es_ajax:
        return JsonResponse({
            'ok': True,
            'id': proveedor.pk,
            'nombre': proveedor.nombre_proveedor,
            'tipo_proveedor': proveedor.tipo_proveedor,
            'tipo_proveedor_display': proveedor.get_tipo_proveedor_display(),
            'rut': proveedor.rut,
            'email': proveedor.email or '—',
            'telefono': proveedor.telefono or '—',
            'direccion': proveedor.direccion or '',
            'costo_flete': f'${int(proveedor.costo_flete):,}'.replace(',', '.'),
            'costo_flete_raw': int(proveedor.costo_flete),
        })

    messages.success(request, f'Proveedor "{nombre}" registrado correctamente con RUT {rut}.')
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')


@admin_required
@require_POST
def editar_proveedor(request, pk):
    proveedor = get_object_or_404(Proveedor, pk=pk)

    rut = normalizar_rut(request.POST.get('rut', '').strip())
    nombre = request.POST.get('nombre_proveedor', '').strip()
    tipo_proveedor = request.POST.get('tipo_proveedor', proveedor.tipo_proveedor).strip()
    email = request.POST.get('email', '').strip().lower()
    telefono = normalizar_telefono(request.POST.get('telefono', '').strip())
    direccion = request.POST.get('direccion', '').strip()
    costo_flete = normalizar_precio(
        request.POST.get('costo_flete'),
        valor_defecto=proveedor.costo_flete
    )

    error = validar_datos_proveedor(rut, nombre, email, telefono, costo_flete, excluir_pk=pk)
    if error:
        messages.error(request, error)
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')

    nombre_anterior = proveedor.nombre_proveedor

    if tipo_proveedor in dict(Proveedor.TIPOS_PROVEEDOR):
        proveedor.tipo_proveedor = tipo_proveedor

    with transaction.atomic():
        proveedor.rut = rut
        proveedor.nombre_proveedor = nombre
        proveedor.email = email
        proveedor.telefono = telefono
        proveedor.direccion = direccion
        proveedor.costo_flete = costo_flete
        proveedor.save()

        if nombre_anterior != nombre:
            Insumo.objects.filter(proveedor_nombre=nombre_anterior).update(proveedor_nombre=nombre)

    messages.success(request, f'Proveedor "{proveedor.nombre_proveedor}" actualizado correctamente.')
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')


@admin_required
@require_POST
def inactivar_proveedor(request, pk):
    proveedor = get_object_or_404(Proveedor, pk=pk)
    proveedor.activo = False
    proveedor.save(update_fields=['activo'])
    messages.warning(
        request,
        f'El proveedor "{proveedor.nombre_proveedor}" quedó inactivo y dejó de mostrarse en órdenes de compra, comparador y selectores.'
    )
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')


@admin_required
@require_POST
def activar_proveedor(request, pk):
    proveedor = get_object_or_404(Proveedor, pk=pk)
    proveedor.activo = True
    proveedor.save(update_fields=['activo'])
    messages.success(
        request,
        f'El proveedor "{proveedor.nombre_proveedor}" fue activado nuevamente y vuelve a estar disponible.'
    )
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')


@admin_required
@require_POST
def eliminar_proveedor(request, pk):
    proveedor = get_object_or_404(Proveedor, pk=pk)

    # CP-022: Impedir eliminar si tiene órdenes de compra asociadas
    if proveedor.ordenes_compra.exists():
        messages.error(
            request,
            f'No se puede eliminar a "{proveedor.nombre_proveedor}" porque tiene órdenes de compra registradas. '
            'Usa el botón "Inactivar" para ocultarlo sin perder el historial.'
        )
        return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')

    nombre = proveedor.nombre_proveedor
    proveedor.delete()
    messages.warning(request, f'El proveedor "{nombre}" fue eliminado definitivamente (no tenía órdenes asociadas).')
    return _redireccion_segura(request, '/panel-admin/inventario/?tab=proveedores')


@admin_required
def lista_notificaciones(request):
    """
    Vista principal del centro de notificaciones con filtros tipo Gmail y soporte de lectura.
    """
    verificar_y_generar_alertas_stock()

    filtro_tipo = request.GET.get('tipo', 'TODOS')
    filtro_estado = request.GET.get('estado', 'TODOS')

    notificaciones = Notificacion.objects.select_related('insumo', 'producto').all()

    if filtro_tipo != 'TODOS':
        notificaciones = notificaciones.filter(tipo=filtro_tipo)

    if filtro_estado == 'NO_LEIDAS':
        notificaciones = notificaciones.filter(leida=False)

    contexto = {
        'notificaciones': notificaciones,
        'filtro_tipo': filtro_tipo,
        'filtro_estado': filtro_estado,
        'total_no_leidas': Notificacion.objects.filter(leida=False).count(),
    }
    return render(request, 'core/gestion_notificaciones.html', contexto)


@admin_required
@require_POST
def marcar_notificacion_leida(request, pk):
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    notificacion = Notificacion.objects.filter(pk=pk).first()

    if notificacion is None:
        if es_ajax:
            return JsonResponse({'ok': False, 'error': 'La notificación solicitada no existe.'}, status=404)
        messages.error(request, 'La notificación solicitada no existe.')
        return redirect('lista_notificaciones')

    if not notificacion.leida:
        notificacion.leida = True
        notificacion.save(update_fields=['leida'])

    if es_ajax:
        return JsonResponse({
            'ok': True,
            'no_leidas': Notificacion.objects.filter(leida=False).count(),
        })

    return redirect('lista_notificaciones')


@admin_required
@require_POST
def marcar_todas_leidas(request):
    Notificacion.objects.filter(leida=False).update(leida=True)
    messages.success(request, 'Todas las notificaciones han sido marcadas como leídas.')
    return redirect('lista_notificaciones')


# ==========================================
# COMPARADOR DE COTIZACIONES DE MOLINERAS (MATERIA PRIMA + FLETE)
# ==========================================

def _url_comparador(insumo_id=None, sacos=None):
    """Arma la URL del comparador conservando el insumo y la cantidad de sacos elegidos."""
    url = reverse('comparar_cotizaciones')
    parametros = {}
    if insumo_id:
        parametros['insumo'] = insumo_id
    if sacos:
        parametros['sacos'] = sacos
    return f'{url}?{urlencode(parametros)}' if parametros else url


@admin_required
def comparar_cotizaciones(request):
    insumos = Insumo.objects.all().order_by('codigo', 'nombre')
    proveedores = Proveedor.objects.filter(activo=True).order_by('nombre_proveedor')

    sacos = limitar_sacos(request.GET.get('sacos', 1))
    insumo = None
    insumo_id = _entero_o_none(request.GET.get('insumo'))
    if insumo_id is not None:
        insumo = insumos.filter(pk=insumo_id).first()

    opciones = calcular_comparacion(insumo, sacos) if insumo else []
    estudio = None
    if insumo:
        # Precio por saco más bajo entre las molineras (solo materia prima), para compararlo con el mercado.
        precio_mas_bajo = min((o['precio_saco'] for o in opciones), default=None)
        estudio = mercado.estudio_mercado(insumo, precio_mas_bajo)
    tab_activa = request.GET.get('tab')
    if not tab_activa:
        tab_activa = 'molineras' if insumo else 'insumos'

    contexto = {
        'insumos': insumos,
        'proveedores': proveedores,
        'insumo': insumo,
        'sacos': sacos,
        'kilos': (insumo.kilos_por_saco * sacos) if insumo else None,
        'opciones': opciones,
        'mejor': opciones[0] if opciones else None,
        'ahorro_maximo': opciones[-1]['diferencia'] if len(opciones) > 1 else None,
        'estudio': estudio,
        'productos_odepa': mercado.PRODUCTOS_ODEPA,
        'resumen_insumos': tabla_comparativa_insumos(),
        'tab_activa': tab_activa,
    }
    return render(request, 'core/comparador_cotizaciones.html', contexto)


@admin_required
@require_POST
def guardar_cotizacion(request):
    """Registra (o actualiza) el precio por saco que cotiza una molinera para un insumo."""
    insumo = Insumo.objects.filter(pk=_entero_o_none(request.POST.get('insumo_id'))).first()
    proveedor = Proveedor.objects.filter(pk=_entero_o_none(request.POST.get('proveedor_id')), activo=True).first()
    sacos = limitar_sacos(request.POST.get('sacos', 1))

    if not insumo:
        messages.error(request, 'Seleccione la materia prima a cotizar.')
        return redirect(_url_comparador())
    destino = _url_comparador(insumo.pk, sacos)

    if not proveedor:
        messages.error(request, 'Seleccione la molinera que entrega la cotización.')
        return redirect(destino)

    precio = normalizar_precio(request.POST.get('precio_saco'), valor_defecto=0)
    if precio <= 0 or precio >= Decimal('100000000'):
        messages.error(request, 'Ingrese un precio por saco mayor a cero.')
        return redirect(destino)

    _, creada = ProveedorInsumo.objects.update_or_create(
        proveedor=proveedor, insumo=insumo, defaults={'precio_ofrecido': precio},
    )
    accion = 'registrada' if creada else 'actualizada'
    messages.success(request, f'Cotización {accion}: {proveedor.nombre_proveedor} ofrece {insumo.nombre} a {clp(precio)} por saco.')
    return redirect(destino)


@admin_required
@require_POST
def actualizar_precios_mercado(request):
    """Vincula el insumo con un producto de ODEPA y descarga los precios de mercado más recientes."""
    insumo = Insumo.objects.filter(pk=_entero_o_none(request.POST.get('insumo_id'))).first()
    sacos = limitar_sacos(request.POST.get('sacos', 1))
    if not insumo:
        messages.error(request, 'Seleccione la materia prima para el estudio de mercado.')
        return redirect(_url_comparador())
    destino = _url_comparador(insumo.pk, sacos)

    producto = request.POST.get('producto_odepa', '').strip()
    if producto not in mercado.PRODUCTOS_ODEPA:
        messages.error(request, 'Seleccione un producto de ODEPA de la lista.')
        return redirect(destino)

    insumo.producto_odepa = producto
    insumo.save(update_fields=['producto_odepa'])
    try:
        cantidad = mercado.actualizar_precios(insumo)
    except mercado.ErrorMercado as exc:
        messages.error(request, f'No se pudieron actualizar los precios de mercado: {exc}')
        return redirect(destino)

    messages.success(request, f'Precios de mercado actualizados desde ODEPA ({cantidad} registros de "{producto}").')
    return redirect(destino)


@admin_required
@require_POST
def eliminar_cotizacion(request, pk):
    cotizacion = get_object_or_404(ProveedorInsumo.objects.select_related('proveedor', 'insumo'), pk=pk)
    insumo_id = cotizacion.insumo_id
    nombre = cotizacion.proveedor.nombre_proveedor
    cotizacion.delete()
    messages.warning(request, f'Se eliminó la cotización de "{nombre}".')
    return redirect(_url_comparador(insumo_id, limitar_sacos(request.POST.get('sacos', 1))))


@admin_required
def historial_precios_insumos(request):
    """
    Vista completa para consultar el historial de precios de materias primas.
    Soporta filtrado por insumo/materia prima, por proveedor y ordenamiento de precios.
    """
    # 1. Parámetros GET recibidos desde la URL
    insumo_id = _entero_o_none(request.GET.get('insumo_id'))
    proveedor_id = _entero_o_none(request.GET.get('proveedor_id'))
    orden = request.GET.get('orden', 'fecha_desc')

    # 2. Listas completas para poblar los selectores de filtro
    lista_insumos = Insumo.objects.all().order_by('nombre')
    lista_proveedores = Proveedor.objects.all().order_by('nombre_proveedor')

    # 3. Consulta base optimizada con select_related
    query_historial = HistorialPrecioInsumo.objects.select_related('insumo', 'proveedor').all()

    # 4. Filtros en servidor
    if insumo_id:
        query_historial = query_historial.filter(insumo_id=insumo_id)
    if proveedor_id:
        query_historial = query_historial.filter(proveedor_id=proveedor_id)

    # 5. Ordenamiento
    if orden == 'precio_asc':
        query_historial = query_historial.order_by('precio_saco')
    elif orden == 'precio_desc':
        query_historial = query_historial.order_by('-precio_saco')
    else:
        query_historial = query_historial.order_by('-fecha_registro')

    contexto = {
        'lista_insumos': lista_insumos,
        'lista_proveedores': lista_proveedores,
        'historial': query_historial,
        'insumo_seleccionado': insumo_id,
        'proveedor_seleccionado': proveedor_id,
        'orden_seleccionado': orden,
    }
    return render(request, 'core/historial_precios.html', contexto)

# ==========================================
# FUNCIONES DE ADMINISTRADOR: GESTIÓN DE USUARIOS, INVENTARIO Y REPORTES
# ==========================================

# ==========================================
# FUNCIONES DE CAJERO: TERMINAL POS, APERTURA Y CIERRE DE CAJA, VENTAS
# ==========================================

def cajero_required(view_func):
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, 'Debe iniciar sesión para acceder al sistema POS.')
            return redirect('login')
        if not (request.user.es_cajero or request.user.es_administrador):
            messages.error(request, 'No tiene permisos de cajero para acceder a esta área.')
            return redirect('inicio')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def caja_abierta_required(view_func):
    """
    Solo se vende con la caja abierta: sin caja, la Terminal POS manda a la apertura de caja
    y una venta (POST) se rechaza. Va debajo de @cajero_required.
    """
    def _wrapped_view(request, *args, **kwargs):
        # Permitir solo visualización (GET) en Modo Vista Previa del Administrador
        if (
            request.method == 'GET'
            and getattr(request.user, 'es_administrador', False)
            and _activar_o_leer_vista_previa(request)
        ):
            return view_func(request, *args, **kwargs)
        
        cajero = getattr(request.user, 'perfil_cajero', None)
        if cajero is None:
            caja, bloqueo = None, 'El punto de venta es solo para cajeros con una caja asignada.'
        else:
            caja, bloqueo = caja_pos.situacion(cajero)

        if caja is None:
            mensaje = bloqueo or 'Antes de vender, declara el monto inicial de tu caja.'
            if request.method == 'POST':
                return JsonResponse({'ok': False, 'error': mensaje}, status=409)
            if cajero is None:
                messages.error(request, mensaje)
                return redirect('inicio_admin' if request.user.es_administrador else 'inicio')
            if not bloqueo:
                messages.info(request, mensaje)    # el bloqueo ya se explica en la pantalla de apertura
            return redirect('apertura_caja')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


@cajero_required
@require_http_methods(['GET', 'POST'])
def apertura_caja(request):
    """
    Apertura de caja: al empezar el turno, el cajero declara el dinero físico que hay en su caja.
    Hasta abrirla no puede vender. El monto se compara con lo contado en el último cierre de esa
    caja física; si no coincide, la observación es obligatoria (reglas en core/caja.py).
    """
    cajero = getattr(request.user, 'perfil_cajero', None)
    if cajero is None:
        messages.error(request, 'Solo un cajero con una caja asignada puede abrir caja.')
        return redirect('inicio_admin' if request.user.es_administrador else 'inicio')

    error = None
    monto_ingresado = ''
    observacion = ''
    if request.method == 'POST':
        monto_ingresado = request.POST.get('monto', '').strip()
        observacion = request.POST.get('observacion', '')
        try:
            caja = caja_pos.abrir_caja(cajero, monto_ingresado, observacion)
        except caja_pos.AperturaInvalida as motivo:
            error = str(motivo)
        else:
            messages.success(request, f'Caja {caja.numero} abierta con {clp(caja.monto_inicial)}. ¡Buen turno!')
            return redirect('inicio_cajero')

    caja, bloqueo = caja_pos.situacion(cajero)
    monto_anterior = caja_pos.monto_turno_anterior(cajero.num_caja_asignada)
    contexto = {
        'caja': caja,                 # su caja abierta hoy (ya puede vender)
        'bloqueo': bloqueo,           # no puede abrir: una caja quedó abierta
        'numero_caja': cajero.num_caja_asignada,
        'turno_actual': Caja.info_turno(),
        'monto_anterior': monto_anterior,
        'monto_anterior_entero': int(monto_anterior) if monto_anterior is not None else '',
        'ahora': timezone.localtime(),
        'error': error,
        'monto_ingresado': monto_ingresado,
        'observacion': observacion,
        'largo_observacion': caja_pos.LARGO_MAXIMO_OBSERVACION,
    }
    return render(request, 'core/apertura_caja.html', contexto, status=400 if error else 200)


@cajero_required
@require_http_methods(['GET', 'POST'])
def cierre_caja(request):
    """
    Cierre de caja: al finalizar el turno, el cajero cuenta el dinero físico de la caja
    y lo registra para la cuadratura del turno (HU-EP004-002).
    """
    cajero = getattr(request.user, 'perfil_cajero', None)
    if cajero is None:
        messages.error(request, 'Solo un cajero con una caja asignada puede cerrar caja.')
        return redirect('inicio_admin' if request.user.es_administrador else 'inicio')

    error = None
    monto_ingresado = ''
    observacion = ''

    if request.method == 'POST':
        monto_ingresado = request.POST.get('monto', '').strip()
        observacion = request.POST.get('observacion', '')
        try:
            cierre = caja_pos.cerrar_caja(cajero, monto_ingresado, observacion)
        except caja_pos.CierreInvalido as motivo:
            error = str(motivo)
        else:
            messages.success(
                request,
                f'Caja {cierre.caja.numero} cerrada con éxito. Estado de cuadratura: {cierre.estado_cuadratura} '
                f'(Contado: {clp(cierre.monto_contado)} | Diferencia: {clp(cierre.diferencia)}).'
            )
            return redirect('cierre_caja')

    caja_abierta = caja_pos.caja_del_cajero(cajero)
    ventas = caja_pos.resumen_ventas_turno(caja_abierta) if caja_abierta else None
    ultimo_cierre = caja_pos.ultimo_cierre_cajero(cajero) if not caja_abierta else None

    contexto = {
        'caja': caja_abierta,
        'numero_caja': cajero.num_caja_asignada,
        'turno_actual': Caja.info_turno(),
        'ventas': ventas,
        'ultimo_cierre': ultimo_cierre,
        'ahora': timezone.localtime(),
        'error': error,
        'monto_ingresado': monto_ingresado,
        'observacion': observacion,
        'largo_observacion': caja_pos.LARGO_MAXIMO_OBSERVACION,
    }
    return render(request, 'core/cierre_caja.html', contexto, status=400 if error else 200)


@cajero_required
@caja_abierta_required
def inicio_cajero(request):

    """
    Vista dedicada para la Terminal POS del Cajero.
    Carga todas las categorías activas y productos disponibles
    para permitir el filtrado instantáneo en el Frontend.
    """
    # 1. Obtener categorías disponibles
    categorias = Categoria.objects.all().order_by('nombre')
    # 2. Obtener productos activos e incluir la relación con su categoría
    productos = Producto.objects.filter(activo=True).select_related('categoria').order_by('nombre')

    es_admin = getattr(request.user, 'es_administrador', False)
    es_vista_previa = es_admin and (
        _activar_o_leer_vista_previa(request) or getattr(request.user, 'perfil_cajero', None) is None
    )

    contexto = {
        'categorias': categorias,
        'productos': productos,
        'es_vista_previa': es_vista_previa,
    }
    return render(request, 'core/inicio_cajero.html', contexto)

@cajero_required
@caja_abierta_required
@require_POST
def finalizar_venta_pos(request):
    """
    Procesa la venta presencial desde la Terminal POS.
    Soporta Pago en Efectivo y Pago con Tarjeta (terminal físico externo sin redirección Webpay).
    """
    try:
        data = json.loads(request.body)
    except Exception:
        data = request.POST

    carrito_items = data.get('items', [])
    metodo_pago = data.get('metodo_pago', 'EFECTIVO').upper()
    monto_efectivo = normalizar_precio(data.get('monto_efectivo', 0))
    cliente_id = data.get('cliente_id')
    try:
        puntos_a_canjear = max(0, int(data.get('puntos_a_canjear') or 0))
    except (ValueError, TypeError):
        puntos_a_canjear = 0

    cliente_pos = None
    if cliente_id:
        cliente_pos = Cliente.objects.select_related('user').filter(pk=cliente_id, user__is_active=True).first()
        if not cliente_pos:
            return JsonResponse({'ok': False, 'error': 'El cliente seleccionado no existe o está inactivo.'}, status=400)

    if puntos_a_canjear > 0 and not cliente_pos:
        return JsonResponse({'ok': False, 'error': 'Debes seleccionar un cliente registrado para canjear puntos.'}, status=400)

    if not carrito_items:
        return JsonResponse({'ok': False, 'error': 'El ticket de venta está vacío.'}, status=400)

    # Validar cantidades (enteras para unidades, hasta 3 decimales para productos por kg)
    cantidades = {}
    for item in carrito_items:
        p_id = _entero_o_none(item.get('id'))
        cant = _decimal_o_none(item.get('cantidad'))
        if p_id is not None and p_id > 0 and cant is not None and cant > 0:
            cantidades[p_id] = cant.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)

    if not cantidades:
        return JsonResponse({'ok': False, 'error': 'No hay productos válidos en la venta.'}, status=400)

    try:
        with transaction.atomic():
            productos = list(
                Producto.objects.select_for_update()
                .filter(pk__in=cantidades.keys(), activo=True)
                .order_by('pk')
            )
            if len(productos) != len(cantidades):
                raise ValueError('Uno o más productos seleccionados ya no están disponibles.')

            for p in productos:
                if p.unidad_medida != 'kg' and cantidades[p.pk] != cantidades[p.pk].to_integral_value():
                    raise ValueError(f'El producto "{p.nombre}" se vende por unidad entera.')

            faltantes = [p.nombre for p in productos if p.stock < cantidades[p.pk]]
            if faltantes:
                raise ValueError(f'Stock insuficiente para: {", ".join(faltantes)}.')

            subtotales = {
                p.pk: (p.precio * cantidades[p.pk]).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
                for p in productos
            }
            total = sum(subtotales.values(), Decimal('0'))
            es_tarjeta = (metodo_pago in ['TARJETA', 'WEBPAY', 'DEBITO', 'CREDITO'])

            pedido = Pedido.objects.create(
                cliente=cliente_pos,
                estado='PAGADO',
                canal='PRESENCIAL',
                cajero=getattr(request.user, 'perfil_cajero', None),
                tipo_entrega='RETIRO',
                direccion_despacho='Venta presencial en Caja',
                subtotal_bruto=total,
                total=total,
            )

            for producto in productos:
                cant = cantidades[producto.pk]
                subtotal = subtotales[producto.pk]
                DetallePedido.objects.create(
                    pedido=pedido,
                    producto=producto,
                    cantidad=cant,
                    precio_unitario=producto.precio,
                    subtotal=subtotal,
                )
                producto.stock = (producto.stock - cant).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                producto.save(update_fields=['stock'])

            if puntos_a_canjear > 0:
                aplicar_canje_en_pedido(pedido, puntos_a_canjear)

            total_final_pagar = pedido.total
            if not es_tarjeta and monto_efectivo < total_final_pagar:
                raise ValueError(
                    f'El efectivo ingresado ({clp(monto_efectivo)}) es menor al total ({clp(total_final_pagar)}).'
                )

            vuelto = (monto_efectivo - total_final_pagar) if (not es_tarjeta and monto_efectivo > total_final_pagar) else Decimal('0.00')

            Pago.objects.create(
                pedido=pedido,
                monto=total_final_pagar,
                metodo='Tarjeta (POS)' if es_tarjeta else 'Efectivo',
                estado='PAGADO',
                codigo_autorizacion=f'POS-TARJ-{pedido.pk:08d}' if es_tarjeta else f'POS-{pedido.pk:08d}',
            )

            puntos_ganados = acreditar_puntos_pedido(pedido)
            saldo_actualizado = obtener_cuenta_puntos(cliente_pos).puntos_acumulados if cliente_pos else 0
    except ValueError as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=400)

    extra_pts = []
    if pedido.puntos_canjeados > 0:
        extra_pts.append(f'Canje: -{clp(pedido.descuento_puntos)}')
    if puntos_ganados > 0:
        extra_pts.append(f'+{puntos_ganados} pts')
    sufijo_pts = f" ({' | '.join(extra_pts)})" if extra_pts else ""

    if es_tarjeta:
        mensaje = f'¡Venta N° {pedido.pk} con tarjeta registrada! Total: {clp(total_final_pagar)}{sufijo_pts}'
    else:
        mensaje = f'¡Venta N° {pedido.pk} registrada! Total: {clp(total_final_pagar)} | Vuelto: {clp(vuelto)}{sufijo_pts}'

    return JsonResponse({
        'ok': True,
        'metodo': 'tarjeta' if es_tarjeta else 'efectivo',
        'pedido_id': pedido.pk,
        'url_comprobante': reverse('comprobante_pedido', args=[pedido.pk]),
        'url_pdf': reverse('descargar_comprobante_pdf', args=[pedido.pk]),
        'total': int(pedido.total),
        'subtotal_bruto': int(pedido.subtotal_bruto),
        'total_clp': clp(pedido.total),
        'vuelto_clp': clp(vuelto),
        'puntos_canjeados': pedido.puntos_canjeados,
        'descuento_puntos': int(pedido.descuento_puntos),
        'puntos_ganados': puntos_ganados,
        'puntos_saldo_nuevo': saldo_actualizado,
        'cliente_nombre': (cliente_pos.user.get_full_name().strip() or cliente_pos.user.username) if cliente_pos else '',
        'mensaje': mensaje,
    })

@cajero_required
@require_GET
def buscar_cliente_pos(request):
    """Busca clientes registrados por nombre, usuario, correo o teléfono para la Terminal POS."""
    termino = (request.GET.get('q') or '').strip()
    if len(termino) < 2:
        return JsonResponse({'ok': True, 'clientes': []})

    clientes_qs = (
        Cliente.objects.select_related('user', 'puntos')
        .filter(user__is_active=True)
        .filter(
            Q(user__username__icontains=termino)
            | Q(user__email__icontains=termino)
            | Q(user__first_name__icontains=termino)
            | Q(user__last_name__icontains=termino)
            | Q(telefono__icontains=termino)
        )[:8]
    )

    resultados = []
    for c in clientes_qs:
        saldo = c.puntos.puntos_acumulados if hasattr(c, 'puntos') else 0
        resultados.append({
            'id': c.pk,
            'nombre': c.user.get_full_name().strip() or c.user.username,
            'username': c.user.username,
            'email': c.user.email,
            'telefono': c.telefono or '',
            'puntos_disponibles': saldo,
        })

    return JsonResponse({'ok': True, 'clientes': resultados})


# --- HISTORIAL DE VENTAS DEL CAJERO (la libreta de su turno) ---

VENTAS_POR_PAGINA_POS = 15
# Estados de una venta ya cobrada (PENDIENTE espera a Webpay; CANCELADO no cuenta)
ESTADOS_VENTA_POS = ['PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO']
# 'PAGADO' lo deja la venta en efectivo; 'APROBADO', Webpay al autorizar la tarjeta
ESTADOS_PAGO_POS = ['PAGADO', 'APROBADO']


def _ventas_pos_de_hoy(request, incluir_anuladas=False):
    """Ventas presenciales cobradas que registró hoy (hora de Chile) el cajero conectado.

    Devuelve (fecha de hoy, queryset). Un administrador sin perfil de cajero no tiene ventas propias.
    """
    hoy = timezone.localdate()
    # Rango del día y no fecha__date: en MySQL, __date con USE_TZ usa CONVERT_TZ y devuelve vacío si el
    # servidor no tiene cargadas las tablas de zonas horarias. (datetime.min.time() es las 00:00: aquí
    # `time` es el módulo que usa time.sleep.)
    inicio = timezone.make_aware(datetime.combine(hoy, datetime.min.time()))
    estados_pedido = ESTADOS_VENTA_POS + (['CANCELADO'] if incluir_anuladas else [])
    estados_pago = ESTADOS_PAGO_POS + (['CANCELADO'] if incluir_anuladas else [])

    ventas = Pedido.objects.filter(
        cajero__user=request.user,
        canal__in=['POS', 'PRESENCIAL'],
        estado__in=estados_pedido,
        pago__estado__in=estados_pago,
        fecha__gte=inicio,
        fecha__lt=inicio + timedelta(days=1),
    )
    return hoy, ventas


def _con_detalles(ventas):
    """Precarga el pago y las líneas de cada venta (con su producto, en el orden en que se agregaron)."""
    return ventas.select_related('pago').prefetch_related(
        Prefetch('detalles', queryset=DetallePedido.objects.select_related('producto').order_by('pk'))
    )


def _unidad_venta_pos(producto):
    return 'kg' if producto.unidad_medida == 'kg' else 'un'


def _formatear_cantidad_venta(detalle):
    cant = Decimal(str(detalle.cantidad))
    if detalle.producto.unidad_medida == 'kg':
        return format(cant.normalize(), 'f').replace('.', ',')
    return str(int(cant))


def _medio_de_pago_pos(pago):
    """'Efectivo' o 'Tarjeta' (Webpay Plus, débito, crédito...)."""
    return 'Efectivo' if (pago.metodo or '').strip().lower() == 'efectivo' else 'Tarjeta'


@cajero_required
@require_GET
def historial_ventas_pos(request):
    """
    Historial de ventas del cajero: solo las ventas presenciales que él registró hoy.
    El resumen (cantidad y total) es del día completo; la lista va paginada.
    """
    hoy, ventas_validas = _ventas_pos_de_hoy(request, incluir_anuladas=False)
    resumen = ventas_validas.aggregate(cantidad=Count('pk'), total=Sum('total'))

    _, ventas_listado = _ventas_pos_de_hoy(request, incluir_anuladas=True)
    paginador = Paginator(_con_detalles(ventas_listado).order_by('-fecha', '-pk'), VENTAS_POR_PAGINA_POS)
    page_obj = paginador.get_page(request.GET.get('page'))
    page_obj.object_list = list(page_obj.object_list)
    for venta in page_obj.object_list:
        venta.numero = f'#{venta.pk:06d}'
        venta.productos_resumen = ', '.join(
            f'{detalle.producto.nombre} ({_formatear_cantidad_venta(detalle)} {_unidad_venta_pos(detalle.producto)})'
            for detalle in venta.detalles.all()
        )
        venta.medio_pago = _medio_de_pago_pos(venta.pago)
        venta.esta_anulada = (venta.estado == 'CANCELADO')

    contexto = {
        'fecha': hoy,
        'cantidad_ventas': resumen['cantidad'],
        'total_ventas': resumen['total'] or Decimal('0'),
        'page_obj': page_obj,
    }
    return render(request, 'core/historial_ventas_pos.html', contexto)


@cajero_required
@require_GET
def detalle_venta_pos(request, pedido_id):
    """
    Detalle de una venta del historial, en JSON, para el modal "Ver detalle".
    Solo responde por ventas del cajero conectado y de hoy: cualquier otra da 404.
    """
    _, ventas = _ventas_pos_de_hoy(request, incluir_anuladas=True)
    venta = _con_detalles(ventas).filter(pk=pedido_id).first()
    if venta is None:
        return JsonResponse({'ok': False, 'error': 'Venta no encontrada.'}, status=404)

    momento = timezone.localtime(venta.fecha)
    items = [
        {
            'producto': detalle.producto.nombre,
            'cantidad': _formatear_cantidad_venta(detalle),
            'unidad': _unidad_venta_pos(detalle.producto),
            'precio_unitario_clp': clp(detalle.precio_unitario),
            'subtotal_clp': clp(detalle.subtotal),
        }
        for detalle in venta.detalles.all()
    ]
    es_anulada = (venta.estado == 'CANCELADO')
    return JsonResponse({
        'ok': True,
        'venta': {
            'id': venta.pk,
            'numero': f'#{venta.pk:06d}',
            'fecha': momento.strftime('%d/%m/%Y'),
            'hora': momento.strftime('%H:%M'),
            'medio_pago': _medio_de_pago_pos(venta.pago),
            'estado': 'Cancelado (Anulado)' if es_anulada else venta.get_estado_display(),
            'es_anulada': es_anulada,
            'total': int(round(venta.total)),
            'total_clp': clp(venta.total),
            'url_pdf': reverse('descargar_comprobante_pdf', args=[venta.pk]),
            'url_anular': '' if es_anulada else reverse('anular_venta_pos', args=[venta.pk]),
            'items': items,
        },
    })

@cajero_required
@require_POST
def anular_venta_pos(request, pedido_id):
    """
    Anula una venta presencial cobrada del turno abierto del cajero:
    cambia Pedido y Pago a CANCELADO, restituye el stock y ajusta puntos de fidelización.
    """
    cajero = getattr(request.user, 'perfil_cajero', None)
    if cajero is None:
        return JsonResponse({'ok': False, 'error': 'Solo un cajero con caja asignada puede anular ventas.'}, status=403)

    caja_abierta = caja_pos.caja_del_cajero(cajero)
    if caja_abierta is None:
        return JsonResponse({'ok': False, 'error': 'Debes tener tu caja abierta para anular una venta del turno.'}, status=409)

    with transaction.atomic():
        venta = (
            Pedido.objects.select_for_update()
            .select_related('pago', 'cliente')
            .filter(
                pk=pedido_id,
                cajero=cajero,
                canal__in=['POS', 'PRESENCIAL'],
            )
            .first()
        )
        if venta is None:
            return JsonResponse({'ok': False, 'error': 'Venta no encontrada.'}, status=404)

        if venta.estado == 'CANCELADO':
            return JsonResponse({'ok': False, 'error': 'Esta venta ya se encuentra anulada.'}, status=400)

        if venta.estado not in ESTADOS_VENTA_POS:
            return JsonResponse({'ok': False, 'error': 'Solo se pueden anular ventas ya cobradas.'}, status=400)

        if venta.fecha < caja_abierta.fecha_apertura:
            return JsonResponse(
                {'ok': False, 'error': 'No puedes anular una venta perteneciente a un turno de caja ya cerrado.'},
                status=409,
            )

        detalles = list(venta.detalles.select_related('producto').all())
        productos_ids = [d.producto_id for d in detalles if d.producto_id]
        productos_map = {
            p.pk: p
            for p in Producto.objects.select_for_update().filter(pk__in=productos_ids).order_by('pk')
        }

        for detalle in detalles:
            prod = productos_map.get(detalle.producto_id)
            if prod is not None:
                prod.stock = (prod.stock + detalle.cantidad).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                prod.save(update_fields=['stock'])

        res_puntos = {'devueltos': 0, 'deducidos': 0}
        if venta.cliente:
            res_puntos = revertir_puntos_venta_anulada(venta)

        venta.estado = 'CANCELADO'
        venta.save(update_fields=['estado'])

        if hasattr(venta, 'pago') and venta.pago:
            venta.pago.estado = 'CANCELADO'
            venta.pago.save(update_fields=['estado'])

    detalles_puntos = []
    if res_puntos['devueltos'] > 0:
        detalles_puntos.append(f"+{res_puntos['devueltos']} pts canjeados reintegrados")
    if res_puntos['deducidos'] > 0:
        detalles_puntos.append(f"-{res_puntos['deducidos']} pts ganados revertidos")

    texto_puntos = f" Puntos: {', '.join(detalles_puntos)}." if detalles_puntos else ""

    return JsonResponse({
        'ok': True,
        'mensaje': f'Venta #{venta.pk:06d} anulada correctamente. Stock restituido y excluida de los totales.{texto_puntos}',
        'puntos': res_puntos,
    })

# --- BANDEJA OPERATIVA DE PEDIDOS WEB (PANEL DEL CAJERO) ---

ESTADOS_OPERATIVOS_WEB = ['PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO']

TRANSICIONES_PEDIDO_WEB = {
    'PAGADO': ('PREPARACION', 'Iniciar preparación'),
    'PREPARACION': ('LISTO', 'Marcar como listo'),
    'LISTO': ('ENTREGADO', 'Confirmar entrega'),
}


def _es_vista_previa_cajero(request):
    es_admin = getattr(request.user, 'es_administrador', False)
    return es_admin and (
        _activar_o_leer_vista_previa(request)
        or getattr(request.user, 'perfil_cajero', None) is None
    )


def _extraer_entrega_y_franja(pedido):
    """Separa dirección física y franja horaria agendada desde direccion_despacho."""
    raw = (pedido.direccion_despacho or '').strip()
    if pedido.tipo_entrega == 'DESPACHO':
        if ' · ' in raw:
            direccion, franja = raw.split(' · ', 1)
            return direccion.strip(), franja.strip()
        return (raw or 'Dirección no especificada'), 'Entrega según disponibilidad'
    return (
        'Retiro en tienda',
        raw if raw else 'Retiro inmediato en local',
    )


@cajero_required
@require_GET
def pedidos_web_pos(request):
    """
    Bandeja operativa para pedidos canal='WEB' con filtro por estado,
    contador de pendientes, distinción Retiro vs Despacho y acceso a comprobante.
    """
    _expirar_pedidos_webpay_vencidos()

    estado_filtro = (request.GET.get('estado') or 'PAGADO').strip().upper()
    if estado_filtro not in {'PAGADO', 'PREPARACION', 'LISTO', 'ENTREGADO', 'TODOS'}:
        estado_filtro = 'PAGADO'

    base_qs = Pedido.objects.filter(canal='WEB', estado__in=ESTADOS_OPERATIVOS_WEB)

    conteos = base_qs.aggregate(
        pagados=Count('pk', filter=Q(estado='PAGADO')),
        preparacion=Count('pk', filter=Q(estado='PREPARACION')),
        listos=Count('pk', filter=Q(estado='LISTO')),
        entregados=Count('pk', filter=Q(estado='ENTREGADO')),
        todos=Count('pk'),
    )
    total_pendientes = (conteos['pagados'] or 0) + (conteos['preparacion'] or 0) + (conteos['listos'] or 0)

    pedidos_qs = (
        base_qs.select_related('cliente', 'cliente__user', 'pago')
        .prefetch_related(
            Prefetch('detalles', queryset=DetallePedido.objects.select_related('producto').order_by('pk'))
        )
    )

    if estado_filtro == 'TODOS':
        pedidos_qs = pedidos_qs.order_by('-fecha', '-pk')
    else:
        pedidos_qs = pedidos_qs.filter(estado=estado_filtro)
        pedidos_qs = pedidos_qs.order_by('-fecha', '-pk') if estado_filtro == 'ENTREGADO' else pedidos_qs.order_by('fecha', 'pk')

    pedidos_lista = list(pedidos_qs)
    for ped in pedidos_lista:
        ped.numero = f'#{ped.pk:06d}'
        ped.es_despacho = (ped.tipo_entrega == 'DESPACHO')
        ped.direccion_limpia, ped.franja_agendada = _extraer_entrega_y_franja(ped)
        ped.telefono_contacto = (
            ped.cliente.telefono
            if (ped.cliente and getattr(ped.cliente, 'telefono', '').strip())
            else ''
        )

        siguiente = TRANSICIONES_PEDIDO_WEB.get(ped.estado)
        ped.siguiente_estado = siguiente[0] if siguiente else ''
        ped.texto_accion = siguiente[1] if siguiente else ''

        items_detalle = []
        for det in ped.detalles.all():
            items_detalle.append({
                'nombre': det.producto.nombre,
                'cantidad': _formatear_cantidad_venta(det),
                'unidad': _unidad_venta_pos(det.producto),
                'subtotal': det.subtotal,
            })
        ped.items_operativos = items_detalle

    contexto = {
        'pedidos': pedidos_lista,
        'estado_filtro': estado_filtro,
        'conteos': conteos,
        'total_pendientes': total_pendientes,
        'es_vista_previa': _es_vista_previa_cajero(request),
    }
    return render(request, 'core/pedidos_web_pos.html', contexto)


@cajero_required
@require_POST
def avanzar_estado_pedido_web(request, pedido_id):
    """
    Avanza atómicamente el estado de un pedido WEB:
    PAGADO -> PREPARACION -> LISTO -> ENTREGADO.
    """
    es_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    filtro_retorno = (request.POST.get('estado_filtro') or 'PAGADO').strip().upper()
    url_retorno = f"{reverse('pedidos_web_pos')}?estado={filtro_retorno}"

    if _es_vista_previa_cajero(request):
        msg = 'Modo Vista Previa: el cambio de estado de pedidos está deshabilitado en modo consulta.'
        if es_ajax:
            return JsonResponse({'ok': False, 'error': msg}, status=403)
        messages.warning(request, msg)
        return redirect(url_retorno)

    estado_esperado = (request.POST.get('estado_actual') or '').strip().upper()

    with transaction.atomic():
        pedido = (
            Pedido.objects.select_for_update()
            .filter(pk=pedido_id, canal='WEB')
            .first()
        )
        if pedido is None:
            msg = 'El pedido web solicitado no existe.'
            if es_ajax:
                return JsonResponse({'ok': False, 'error': msg}, status=404)
            messages.error(request, msg)
            return redirect(url_retorno)

        if estado_esperado and pedido.estado != estado_esperado:
            msg = f'El pedido #{pedido.pk:06d} ya cambió de estado a "{pedido.get_estado_display()}".'
            if es_ajax:
                return JsonResponse({'ok': False, 'error': msg}, status=409)
            messages.info(request, msg)
            return redirect(url_retorno)

        transicion = TRANSICIONES_PEDIDO_WEB.get(pedido.estado)
        if not transicion:
            msg = f'El pedido #{pedido.pk:06d} en estado "{pedido.get_estado_display()}" no admite más avances.'
            if es_ajax:
                return JsonResponse({'ok': False, 'error': msg}, status=400)
            messages.warning(request, msg)
            return redirect(url_retorno)

        nuevo_estado, _ = transicion
        pedido.estado = nuevo_estado
        pedido.save(update_fields=['estado'])

    mensaje = f'Pedido Web #{pedido.pk:06d} actualizado a "{pedido.get_estado_display()}".'
    if es_ajax:
        return JsonResponse({
            'ok': True,
            'pedido_id': pedido.pk,
            'nuevo_estado': pedido.estado,
            'nuevo_estado_display': pedido.get_estado_display(),
            'mensaje': mensaje,
        })

    messages.success(request, mensaje)
    return redirect(url_retorno)

# ==========================================
# FUNCIONES DE CAJERO: TERMINAL POS, APERTURA Y CIERRE DE CAJA, VENTAS
# ==========================================

# ==========================================
# FUNCIONES DE INICIO, REGISTRO DE USUARIOS
# ==========================================

def login_view(request):
    if request.user.is_authenticated:
        return redireccionar_por_rol(request.user)

    next_url = request.GET.get('next') or request.POST.get('next')

    if request.method == 'POST':
        identificador = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')

        if not identificador or not password:
            messages.error(request, 'Por favor, ingrese su correo o usuario y contraseña.')
            return render(request, 'core/login.html', {'next': next_url})

        # Límite de intentos fallidos por IP + identificador (máximo 5 intentos en 5 minutos)
        ip_cliente = request.META.get('REMOTE_ADDR', '0.0.0.0')
        clave_intentos = f"login_intentos:{ip_cliente}:{identificador.lower()}"
        intentos = cache.get(clave_intentos, 0)
        if intentos >= 5:
            messages.error(request, 'Demasiados intentos fallidos. Espera 5 minutos antes de volver a intentarlo.')
            return render(request, 'core/login.html', {'next': next_url}, status=429)

        candidatos = Usuario.objects.filter(
            Q(username__iexact=identificador) | Q(email__iexact=identificador)
        )
        usuario_encontrado = next(
            (
                u for u in candidatos
                if u.username == identificador or (u.email and u.email.lower() == identificador.lower())
            ),
            None,
        )

        user = (
            authenticate(request, username=usuario_encontrado.username, password=password)
            if usuario_encontrado is not None
            else None
        )

        if user is not None:
            if not user.is_active:
                messages.error(request, 'Esta cuenta se encuentra desactivada.')
                return render(request, 'core/login.html', {'next': next_url})

            cache.delete(clave_intentos)
            login(request, user)
            request.session.pop('boletas_simuladas', None)

            if next_url and url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)

            return redireccionar_por_rol(user)
        elif (
            usuario_encontrado is not None
            and not usuario_encontrado.is_active
            and usuario_encontrado.check_password(password)
        ):
            messages.error(request, 'Esta cuenta se encuentra desactivada.')
            return render(request, 'core/login.html', {'next': next_url})
        else:
            cache.set(clave_intentos, intentos + 1, timeout=300)
            messages.error(request, 'Credenciales incorrectas. Verifique sus datos e intente nuevamente.')

    return render(request, 'core/login.html', {'next': next_url})


@require_POST
def logout_view(request):
    logout(request)
    messages.info(request, 'Has cerrado sesión correctamente.')
    return redirect('inicio')


def registro_view(request):
    if request.user.is_authenticated:
        return redirect('inicio')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip().lower()
        telefono = normalizar_telefono(request.POST.get('telefono', '').strip())
        password = request.POST.get('password', '')
        password_confirm = request.POST.get('password_confirm', '')

        region = request.POST.get('region', '').strip()
        comuna = request.POST.get('comuna', '').strip()
        direccion1 = request.POST.get('direccion1', '').strip()
        direccion2 = request.POST.get('direccion2', '').strip()
        indicaciones = request.POST.get('indicaciones', '').strip()

        errores = []

        if not (username and first_name and last_name and email and telefono and password and password_confirm and region and comuna and direccion1):
            errores.append('Por favor completa todos los campos obligatorios.')

        if email:
            try:
                validate_email(email)
            except ValidationError:
                errores.append('Ingresa un correo electrónico válido.')

        if not validar_telefono_chileno(telefono):
            errores.append('Ingresa un teléfono válido de 9 dígitos (ej: +56 9 1234 5678).')
        
        if password != password_confirm:
            errores.append('Las contraseñas no coinciden.')

        if len(password) < 6:
            errores.append('La contraseña debe tener al menos 6 caracteres.')

        if username:
            try:
                UnicodeUsernameValidator()(username)
            except ValidationError:
                errores.append('El nombre de usuario solo puede contener letras, números y los caracteres @/./+/-/_.')

        if Usuario.objects.filter(username__iexact=username).exists():
            errores.append('Ya existe una cuenta registrada con este nombre de usuario.')

        if Usuario.objects.filter(email__iexact=email).exists():
            errores.append('El correo electrónico ya se encuentra registrado.')

        if errores:
            for err in errores:
                messages.error(request, err)
            return render(request, 'core/registro.html', {
                'datos': {
                    'username': username,
                    'first_name': first_name,
                    'last_name': last_name,
                    'email': email,
                    'telefono': telefono,
                    'region': region,
                    'comuna': comuna,
                    'direccion1': direccion1,
                    'direccion2': direccion2,
                    'indicaciones': indicaciones,
                }
            })

        try:
            with transaction.atomic():
                user = Usuario.objects.create_user(
                    username=username,
                    email=email,
                    password=password,
                    first_name=first_name,
                    last_name=last_name,
                    rol='CLIENTE'
                )

                partes_dir = [direccion1]
                if direccion2:
                    partes_dir.append(direccion2)
                partes_dir.append(comuna)
                partes_dir.append(region)
                direccion_completa = ", ".join(partes_dir)
                if indicaciones:
                    direccion_completa += f" (Ref: {indicaciones})"

                cliente = Cliente.objects.create(
                    user=user,
                    direccion=direccion_completa[:255],
                    telefono=telefono or "+56 9"
                )

                PuntosFidelizacion.objects.create(
                    cliente=cliente,
                    puntos_acumulados=0
                )

                login(request, user)
                messages.success(request, f'¡Bienvenido/a a Los Tres Spa, {first_name}! Tu cuenta ha sido creada exitosamente.')
                return redirect('inicio')

        except Exception as e:
            messages.error(request, f'Ocurrió un error al procesar el registro: {str(e)}')
            return render(request, 'core/registro.html', {'datos': request.POST})

    return render(request, 'core/registro.html')

# ==========================================
# FUNCIONES DE INICIO Y REGISTRO DE USUARIOS
# ==========================================

# Vistas de páginas informativas: Términos y Condiciones, Políticas de Privacidad

def terminos_condiciones(request):
    return render(request, 'core/terminos_condiciones.html')


def politicas_privacidad(request):
    return render(request, 'core/politicas_privacidad.html')


# ========================================================================================
# RQF9: GESTIÓN DE ÓRDENES DE COMPRA (MOLINERAS Y MATERIAS PRIMAS)
# ========================================================================================

def _generar_codigo_orden_compra():
    """Genera un código correlativo único anual como OC-2026-0001."""
    año_actual = timezone.now().year
    prefijo = f"OC-{año_actual}-"
    ultima_orden = OrdenCompra.objects.filter(codigo__startswith=prefijo).order_by('-id').first()
    if ultima_orden:
        try:
            ultimo_correlativo = int(ultima_orden.codigo.split('-')[-1])
            siguiente = ultimo_correlativo + 1
        except (ValueError, IndexError):
            siguiente = OrdenCompra.objects.count() + 1
    else:
        siguiente = 1
    return f"{prefijo}{siguiente:04d}"


@admin_required
def lista_ordenes_compra(request):
    """
    Vista principal del apartado de Órdenes de Compra (RQF9).
    Permite listar, filtrar por estado o proveedor y ver métricas clave.
    """
    ordenes = OrdenCompra.objects.select_related('proveedor', 'administrador').prefetch_related('detalles__insumo').all()

    # Filtros
    estado_filtro = request.GET.get('estado', '').strip()
    proveedor_id = request.GET.get('proveedor', '').strip()
    busqueda = request.GET.get('q', '').strip()

    if estado_filtro:
        ordenes = ordenes.filter(estado=estado_filtro)
    if proveedor_id:
        ordenes = ordenes.filter(proveedor_id=proveedor_id)
    if busqueda:
        ordenes = ordenes.filter(
            Q(codigo__icontains=busqueda) |
            Q(proveedor__nombre_proveedor__icontains=busqueda) |
            Q(contacto_nombre__icontains=busqueda)
        )

    # Métricas del panel
    total_ordenes = OrdenCompra.objects.count()
    monto_total_compras = OrdenCompra.objects.exclude(estado='CANCELADA').aggregate(total=Sum('total'))['total'] or 0
    ordenes_pendientes = OrdenCompra.objects.filter(estado__in=['EMITIDA', 'ENVIADA']).count()
    ordenes_recibidas = OrdenCompra.objects.filter(estado='RECEPCIONADA').count()

    proveedores = Proveedor.objects.filter(activo=True).order_by('nombre_proveedor')

    contexto = {
        'ordenes': ordenes,
        'proveedores': proveedores,
        'estado_filtro': estado_filtro,
        'proveedor_id': proveedor_id,
        'busqueda': busqueda,
        'total_ordenes': total_ordenes,
        'monto_total_compras': monto_total_compras,
        'ordenes_pendientes': ordenes_pendientes,
        'ordenes_recibidas': ordenes_recibidas,
        'estados_choices': OrdenCompra.ESTADOS,
    }
    return render(request, 'core/ordenes_compra/lista.html', contexto)


@admin_required
@require_GET
def graficos_adquisicion(request):
    """Datos en JSON de los gráficos de órdenes de compra (gasto por molinera, estado y materia prima)."""
    return JsonResponse(metricas_kpi.graficos_adquisicion())


@admin_required
@require_GET
def detalle_adquisicion(request):
    """Detalle en JSON de la molinera, estado o materia prima marcados en los gráficos de adquisición."""
    datos = metricas_kpi.detalle_adquisicion(request.GET.get('tipo', ''), request.GET.get('valor', ''))
    if datos is None:
        return JsonResponse({'error': 'Elemento no válido.'}, status=400)
    return JsonResponse(datos)

def _tarifas_proveedores_json():
    """Serializa las tarifas vigentes por proveedor e insumo para autocompletar en JS."""
    tarifas = ProveedorInsumo.objects.filter(proveedor__activo=True).select_related('proveedor', 'insumo')
    tarifas_dict = {f"{t.proveedor_id}_{t.insumo_id}": float(t.precio_ofrecido) for t in tarifas}
    return json.dumps(tarifas_dict)


def _leer_y_validar_formulario_orden(request):
    """
    Valida los campos comunes de creación y edición de una Orden de Compra.
    Retorna (datos_dict, None) si es válido o (None, mensaje_error) si falla.
    """
    proveedor_id = request.POST.get('proveedor')
    if not proveedor_id:
        return None, 'Debe seleccionar un proveedor o molinera destinatario.'

    proveedor = Proveedor.objects.filter(pk=_entero_o_none(proveedor_id), activo=True).first()
    if not proveedor:
        return None, 'El proveedor seleccionado no existe o está inactivo.'

    contacto_nombre = request.POST.get('contacto_nombre', '').strip()
    contacto_email = request.POST.get('contacto_email', '').strip().lower()
    contacto_telefono = request.POST.get('contacto_telefono', '').strip()
    condiciones_pago = request.POST.get('condiciones_pago', '').strip()
    observaciones = request.POST.get('observaciones', '').strip()

    if contacto_email:
        try:
            validate_email(contacto_email)
        except ValidationError:
            return None, 'Ingresa un correo electrónico de contacto válido (ej: ventas@molinera.cl).'

    costo_flete = normalizar_precio(request.POST.get('costo_flete', '0'), valor_defecto='0')
    if costo_flete < 0:
        return None, 'El costo de flete no puede ser negativo.'

    fecha_entrega_raw = request.POST.get('fecha_entrega_esperada', '').strip()
    fecha_entrega = None
    if fecha_entrega_raw:
        fecha_entrega = parse_date(fecha_entrega_raw)
        if fecha_entrega is None:
            return None, 'La fecha de entrega esperada no tiene un formato válido (AAAA-MM-DD).'

    insumos_ids = request.POST.getlist('insumo_id[]')
    cantidades_sacos = request.POST.getlist('cantidad_sacos[]')
    precios_unitarios = request.POST.getlist('precio_unitario[]')
    kilos_saco = request.POST.getlist('kilos_por_saco[]')

    filas_validas = []
    for i in range(len(insumos_ids)):
        ins_raw = str(insumos_ids[i]).strip()
        if not ins_raw:
            continue

        insumo = Insumo.objects.filter(pk=_entero_o_none(ins_raw)).first()
        if not insumo:
            return None, 'Una de las materias primas seleccionadas no es válida.'

        cant_raw = cantidades_sacos[i] if i < len(cantidades_sacos) else ''
        cant = _entero_o_none(cant_raw)
        if cant is None or cant < 1:
            return None, f'La cantidad de envases para "{insumo.nombre}" debe ser mayor o igual a 1.'

        kilos_raw = kilos_saco[i] if i < len(kilos_saco) else ''
        k_saco = _decimal_o_none(kilos_raw)
        if k_saco is None or k_saco <= 0:
            return None, f'El contenido por envase de "{insumo.nombre}" no puede quedar vacío ni ser 0.'
        if insumo.unidad_medida == 'un.' and k_saco != k_saco.to_integral_value():
            return None, f'El contenido por envase de "{insumo.nombre}" (en unidades) debe ser un entero mayor o igual a 1.'

        precio_raw = precios_unitarios[i] if i < len(precios_unitarios) else ''
        if str(precio_raw).strip() == '':
            return None, f'Debes indicar el precio por envase para "{insumo.nombre}".'
        precio = normalizar_precio(precio_raw, valor_defecto='-1')
        if precio < 0:
            return None, f'El precio por envase de "{insumo.nombre}" no puede ser negativo.'

        filas_validas.append((insumo, cant, precio, k_saco.quantize(Decimal('0.01'))))

    if not filas_validas:
        return None, 'Debe incluir al menos una materia prima o insumo en la orden.'

    return {
        'proveedor': proveedor,
        'contacto_nombre': contacto_nombre or proveedor.nombre_proveedor,
        'contacto_email': contacto_email or (proveedor.email or '').strip().lower(),
        'contacto_telefono': contacto_telefono or proveedor.telefono,
        'condiciones_pago': condiciones_pago or 'Transferencia contra entrega',
        'observaciones': observaciones,
        'costo_flete': costo_flete,
        'fecha_entrega_esperada': fecha_entrega,
        'filas_validas': filas_validas,
    }, None


def _guardar_detalles_orden(orden, filas_validas):
    """Crea las líneas de detalle de la orden y recalcula subtotal y total."""
    for insumo, cant, precio, k_saco in filas_validas:
        DetalleOrdenCompra.objects.create(
            orden=orden,
            insumo=insumo,
            cantidad_sacos=cant,
            kilos_por_saco=k_saco,
            precio_unitario=precio,
        )

    orden.calcular_totales()

@admin_required
def crear_orden_compra(request):
    """
    Formulario interactivo para emitir una nueva orden de compra a una molinera (RQF9).
    """
    if request.method == 'POST':
        datos, error = _leer_y_validar_formulario_orden(request)
        if error:
            messages.error(request, error)
            return redirect('crear_orden_compra')

        proveedor = datos['proveedor']
        with transaction.atomic():
            codigo = _generar_codigo_orden_compra()
            orden = OrdenCompra.objects.create(
                codigo=codigo,
                proveedor=proveedor,
                administrador=request.user,
                fecha_entrega_esperada=datos['fecha_entrega_esperada'],
                contacto_nombre=datos['contacto_nombre'],
                contacto_email=datos['contacto_email'],
                contacto_telefono=datos['contacto_telefono'],
                costo_flete=datos['costo_flete'],
                condiciones_pago=datos['condiciones_pago'],
                observaciones=datos['observaciones'],
                estado='EMITIDA',
            )
            _guardar_detalles_orden(orden, datos['filas_validas'])

            # Si el proveedor no tenía correo registrado y se ingresó uno válido al emitir, se completa su ficha
            if not proveedor.email and datos['contacto_email']:
                if not Proveedor.objects.filter(email__iexact=datos['contacto_email']).exclude(pk=proveedor.pk).exists():
                    proveedor.email = datos['contacto_email']
                    proveedor.save(update_fields=['email'])

        messages.success(
            request,
            f'Orden de Compra {orden.codigo} generada con éxito por un total de ${orden.total:,.0f} CLP.',
        )
        if not orden.correo_destino:
            messages.warning(
                request,
                f'Atención: el proveedor {proveedor.nombre_proveedor} no tiene correo electrónico registrado. '
                'Debes completar el correo editando la orden o la ficha del proveedor antes de poder enviarla.',
            )
        return redirect('lista_ordenes_compra')
    # Parámetros iniciales preseleccionados (si se llega desde el comparador de cotizaciones)
    prov_pre = request.GET.get('proveedor')
    ins_pre = request.GET.get('insumo')

    contexto = {
        'proveedores': Proveedor.objects.filter(activo=True).order_by('nombre_proveedor'),
        'insumos': Insumo.objects.all().order_by('nombre'),
        'prov_pre': prov_pre,
        'ins_pre': ins_pre,
        'tarifas_json': _tarifas_proveedores_json(),
        'codigo_sugerido': _generar_codigo_orden_compra(),
        'orden': None,
        'modo_edicion': False,
    }
    return render(request, 'core/ordenes_compra/crear.html', contexto)

@admin_required
def editar_orden_compra(request, pk):
    """
    Permite editar una orden de compra emitida o enviada (correo de contacto, condiciones,
    fecha de entrega, flete y materias primas) antes de que sea recepcionada o cancelada.
    """
    orden = get_object_or_404(
        OrdenCompra.objects.select_related('proveedor').prefetch_related('detalles__insumo'),
        pk=pk,
    )

    if not orden.es_editable:
        messages.error(
            request,
            f'La orden {orden.codigo} está en estado "{orden.get_estado_display()}" y ya no puede editarse.',
        )
        return redirect('lista_ordenes_compra')

    if request.method == 'POST':
        datos, error = _leer_y_validar_formulario_orden(request)
        if error:
            messages.error(request, error)
            return redirect('editar_orden_compra', pk=orden.pk)

        proveedor = datos['proveedor']
        with transaction.atomic():
            orden.proveedor = proveedor
            orden.fecha_entrega_esperada = datos['fecha_entrega_esperada']
            orden.contacto_nombre = datos['contacto_nombre']
            orden.contacto_email = datos['contacto_email']
            orden.contacto_telefono = datos['contacto_telefono']
            orden.costo_flete = datos['costo_flete']
            orden.condiciones_pago = datos['condiciones_pago']
            orden.observaciones = datos['observaciones']
            orden.save(update_fields=[
                'proveedor',
                'fecha_entrega_esperada',
                'contacto_nombre',
                'contacto_email',
                'contacto_telefono',
                'costo_flete',
                'condiciones_pago',
                'observaciones',
            ])

            orden.detalles.all().delete()
            _guardar_detalles_orden(orden, datos['filas_validas'])

            # Sincronizar correo en el proveedor si estaba vacío
            if not proveedor.email and datos['contacto_email']:
                if not Proveedor.objects.filter(email__iexact=datos['contacto_email']).exclude(pk=proveedor.pk).exists():
                    proveedor.email = datos['contacto_email']
                    proveedor.save(update_fields=['email'])

        messages.success(
            request,
            f'Orden de Compra {orden.codigo} actualizada correctamente (Total: ${orden.total:,.0f} CLP).',
        )
        return redirect('lista_ordenes_compra')

    # Asegurar que el proveedor actual aparezca en el selector incluso si fue inactivado después
    proveedores_qs = Proveedor.objects.filter(Q(activo=True) | Q(pk=orden.proveedor_id)).order_by('nombre_proveedor')

    contexto = {
        'proveedores': proveedores_qs,
        'insumos': Insumo.objects.all().order_by('nombre'),
        'prov_pre': str(orden.proveedor_id),
        'ins_pre': None,
        'tarifas_json': _tarifas_proveedores_json(),
        'codigo_sugerido': orden.codigo,
        'orden': orden,
        'modo_edicion': True,
    }
    return render(request, 'core/ordenes_compra/crear.html', contexto)


@admin_required
def ver_orden_compra_pdf(request, pk):
    """Visualización directa en el navegador del documento PDF de la Orden de Compra."""
    orden = get_object_or_404(OrdenCompra.objects.select_related('proveedor', 'administrador').prefetch_related('detalles__insumo'), pk=pk)
    pdf_bytes = generar_orden_compra_pdf(orden)
    respuesta = HttpResponse(pdf_bytes, content_type='application/pdf')
    respuesta['Content-Disposition'] = f'inline; filename="Orden_Compra_{orden.codigo}.pdf"'
    return respuesta


@admin_required
def descargar_orden_compra_pdf(request, pk):
    """Descarga forzada del archivo PDF de la Orden de Compra formal."""
    orden = get_object_or_404(OrdenCompra.objects.select_related('proveedor', 'administrador').prefetch_related('detalles__insumo'), pk=pk)
    pdf_bytes = generar_orden_compra_pdf(orden)
    respuesta = HttpResponse(pdf_bytes, content_type='application/pdf')
    respuesta['Content-Disposition'] = f'attachment; filename="Orden_Compra_{orden.codigo}.pdf"'
    return respuesta


@admin_required
def enviar_orden_compra_email(request, pk):
    """
    Envía la orden de compra con el archivo PDF adjunto por correo electrónico a la molinera (RQF9).
    Impide el envío si no existe un correo válido configurado (CP-040).
    """
    orden = get_object_or_404(
        OrdenCompra.objects.select_related('proveedor', 'administrador').prefetch_related('detalles__insumo'),
        pk=pk,
    )

    if orden.estado == 'CANCELADA':
        messages.error(request, f'No se puede enviar la orden {orden.codigo} porque se encuentra cancelada.')
        return redirect('lista_ordenes_compra')

    destinatario = orden.correo_destino
    if not destinatario:
        messages.error(
            request,
            f'No se puede enviar la orden {orden.codigo}: el proveedor {orden.proveedor.nombre_proveedor} '
            'no tiene un correo electrónico registrado. Completa el correo del proveedor o edita la orden antes de enviarla.',
        )
        return redirect('lista_ordenes_compra')

    try:
        validate_email(destinatario)
    except ValidationError:
        messages.error(
            request,
            f'El correo electrónico "{destinatario}" registrado para {orden.proveedor.nombre_proveedor} no es válido. '
            'Edita la orden o la ficha del proveedor para corregirlo antes de enviarla.',
        )
        return redirect('lista_ordenes_compra')

    try:
        pdf_bytes = generar_orden_compra_pdf(orden)
        asunto = f"Orden de Compra {orden.codigo} - Panadería Los Tres Spa"
        cuerpo = f"""Estimados señores de {orden.proveedor.nombre_proveedor},

Junto con saludarles cordialmente, remitimos adjunta la Orden de Compra N° {orden.codigo} emitida por Panadería Los Tres Spa.

Resumen del requerimiento:
- Número de Orden: {orden.codigo}
- Total a facturar: ${orden.total:,.0f} CLP
- Condiciones de pago: {orden.condiciones_pago}
- Fecha estimada de entrega: {orden.fecha_entrega_esperada.strftime('%d/%m/%Y') if orden.fecha_entrega_esperada else 'A coordinar'}

Agradecemos confirmar la recepción del documento y la programación del despacho de las materias primas.

Atentamente,
{orden.administrador.get_full_name() if orden.administrador else 'Administración General'}
Panadería Los Tres Spa
"""
        remitente = getattr(settings, 'DEFAULT_FROM_EMAIL', 'contacto@lostresspa.cl')
        email = EmailMessage(
            subject=asunto,
            body=cuerpo,
            from_email=remitente,
            to=[destinatario],
        )
        email.attach(f"Orden_Compra_{orden.codigo}.pdf", pdf_bytes, 'application/pdf')
        email.send(fail_silently=False)

        orden.enviada_por_email = True
        orden.fecha_envio_email = timezone.now()
        if orden.estado == 'EMITIDA':
            orden.estado = 'ENVIADA'
        orden.save(update_fields=['enviada_por_email', 'fecha_envio_email', 'estado'])

        messages.success(
            request,
            f'Orden de Compra {orden.codigo} enviada con éxito por correo electrónico a {destinatario} con el PDF adjunto.',
        )
    except Exception as e:
        messages.error(request, f'No fue posible enviar el correo a {destinatario}: {str(e)}')

    return redirect('lista_ordenes_compra')


@admin_required
def enviar_orden_compra_mensaje(request, pk):
    """
    Genera un mensaje formal para la molinera y abre el canal de WhatsApp Web con el texto preparado (RQF9).
    """
    orden = get_object_or_404(OrdenCompra.objects.select_related('proveedor'), pk=pk)
    telefono = orden.contacto_telefono or orden.proveedor.telefono or ''
    tel_limpio = re.sub(r'[^\d]', '', telefono)
    if tel_limpio.startswith('9') and len(tel_limpio) == 9:
        tel_limpio = '56' + tel_limpio

    texto_mensaje = (
        f"Hola estimados {orden.proveedor.nombre_proveedor}, les saludamos de Panadería Los Tres Spa. "
        f"Hemos emitido la Orden de Compra formal N° {orden.codigo} por un monto total de ${orden.total:,.0f} CLP "
        f"para suministro de materias primas. Condiciones: {orden.condiciones_pago}. "
        f"Solicitamos confirmar recepción y disponibilidad para entrega. ¡Muchas gracias!"
    )
    url_whatsapp = f"https://api.whatsapp.com/send?phone={tel_limpio}&text={quote(texto_mensaje)}"

    orden.enviada_por_mensaje = True
    orden.fecha_envio_mensaje = timezone.now()
    if orden.estado == 'EMITIDA':
        orden.estado = 'ENVIADA'
    orden.save(update_fields=['enviada_por_mensaje', 'fecha_envio_mensaje', 'estado'])

    messages.info(request, f'Se abrió el canal de mensaje para la molinera {orden.proveedor.nombre_proveedor}.')
    return redirect(url_whatsapp)


@admin_required
@require_POST
def cambiar_estado_orden_compra(request, pk):
    """Actualiza el estado de una orden de compra e ingresa stock a bodega al recepcionarla."""
    nuevo_estado = request.POST.get('nuevo_estado')
    if nuevo_estado not in dict(OrdenCompra.ESTADOS):
        messages.error(request, 'El estado seleccionado no es válido.')
        return redirect('lista_ordenes_compra')

    with transaction.atomic():
        orden = get_object_or_404(
            OrdenCompra.objects.select_for_update().select_related('proveedor'),
            pk=pk,
        )

        # 1. Idempotencia y protección de estados terminales
        if orden.estado == 'RECEPCIONADA':
            if nuevo_estado == 'RECEPCIONADA':
                messages.info(
                    request,
                    f'La orden {orden.codigo} ya había sido recepcionada anteriormente; no se duplicó el stock.',
                )
            else:
                messages.warning(
                    request,
                    f'La orden {orden.codigo} ya fue recepcionada en bodega y su estado no puede revertirse.',
                )
            return redirect('lista_ordenes_compra')

        if orden.estado == 'CANCELADA':
            if nuevo_estado == 'CANCELADA':
                messages.info(request, f'La orden {orden.codigo} ya se encontraba anulada/rechazada.')
            else:
                messages.error(
                    request,
                    f'La orden {orden.codigo} está anulada/rechazada y no puede reactivarse ni recepcionarse.',
                )
            return redirect('lista_ordenes_compra')

        if nuevo_estado == 'RECEPCIONADA':
            detalles = list(orden.detalles.select_related('insumo').all())
            if not detalles:
                messages.error(request, f'La orden {orden.codigo} no tiene ítems para ingresar a bodega.')
                return redirect('lista_ordenes_compra')

            insumos_afectados = {}
            for detalle in detalles:
                insumo = Insumo.objects.select_for_update().get(pk=detalle.insumo_id)
                precio_anterior = insumo.precio_saco
                tipo_envase = insumo.envase_referencia

                # 2. Ingreso individual de envases comprados
                EnvaseInsumo.objects.bulk_create([
                    EnvaseInsumo(
                        insumo=insumo,
                        tipo=tipo_envase,
                        contenido=detalle.kilos_por_saco,
                        restante=detalle.kilos_por_saco,
                        precio=detalle.precio_unitario,
                        proveedor=orden.proveedor,
                    )
                    for _ in range(detalle.cantidad_sacos)
                ])

                # Actualizar referencia de precio y capacidad del insumo si la orden trae valor > 0
                if detalle.precio_unitario > 0:
                    insumo.precio_saco = detalle.precio_unitario
                    insumo.kilos_por_saco = detalle.kilos_por_saco
                    insumo.proveedor_nombre = orden.proveedor.nombre_proveedor
                    insumo.save(update_fields=['precio_saco', 'kilos_por_saco', 'precio_unitario', 'proveedor_nombre'])

                # 4. Trazabilidad de costos en HistorialPrecioInsumo
                _registrar_precio(
                    insumo=insumo,
                    proveedor=orden.proveedor,
                    precio_anterior=precio_anterior,
                    origen=f'Recepción Orden de Compra {orden.codigo}',
                )

                insumos_afectados[insumo.pk] = insumo

            # 3. Recálculo de stock total en cada insumo afectado
            for insumo in insumos_afectados.values():
                insumo.actualizar_stock()

        orden.estado = nuevo_estado
        orden.save(update_fields=['estado'])

    if nuevo_estado == 'RECEPCIONADA':
        verificar_y_generar_alertas_stock(request)
        messages.success(
            request,
            f'Orden {orden.codigo} recepcionada con éxito: envases ingresados, stock actualizado y costos registrados.',
        )
    elif nuevo_estado == 'CANCELADA':
        messages.warning(
            request,
            f'Orden {orden.codigo} anulada/rechazada. No afectará el inventario ni los totales de inversión.',
        )
    else:
        messages.success(request, f'Estado de la orden {orden.codigo} actualizado a: {orden.get_estado_display()}.')

    return redirect('lista_ordenes_compra')