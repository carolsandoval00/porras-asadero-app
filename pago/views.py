import calendar
from decimal import Decimal
from datetime import date, timedelta, datetime

from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Sum, Q, Count
from django.db.models.functions import ExtractMonth
from django.utils import timezone
from django.http import JsonResponse, HttpResponse
from itertools import groupby
from urllib.parse import urlencode

from .models import Pago, Caja
from .forms import PagoForm, CajaForm
from pedidos.models import Pedido
from pedidos.views import encabezado_reporte, _respuesta_excel  # logo + estilo de los reportes


# ── DATOS DEL ASADERO (para el recibo) ──────────────────────────────
# Cambia estos datos por los reales
ASADERO = {
    'nombre':    'Porras Asadero',
    'nit':       '000.000.000-0',
    'direccion': 'Calle 00 # 00-00',
    'telefono':  '300 000 0000',
}


def _pesos(valor):
    """Formatea un monto con puntos de miles: 100000 -> '100.000'."""
    return f'{int(round(valor or 0)):,}'.replace(',', '.')


def _solo_cajero_admin(request):
    """Retorna True si el usuario NO tiene permiso (es mesero u otro rol no autorizado)."""
    return not (request.user.rol in ('ADMIN', 'CAJERO') or request.user.is_superuser)


def _resolver_filtro_fecha(request):
    """Lee el filtro de fechas del GET (mismo esquema que el de Pedidos/Órdenes:
    Todas / Hoy / Próximas / Pasadas / Día específico / Mes específico / Rango)
    y calcula el rango real (efectivo_desde/efectivo_hasta) que hay que aplicar
    a la consulta de pagos. Nunca permite que los campos manuales caigan después de hoy.
    """
    hoy_date = timezone.localdate()
    hoy = hoy_date.isoformat()

    filtro_fecha = request.GET.get('filtro_fecha', '').strip()
    fecha_dia    = request.GET.get('fecha_dia', '').strip()
    fecha_mes    = request.GET.get('fecha_mes', '').strip()  # formato 'YYYY-MM'
    fecha_desde  = request.GET.get('fecha_desde', '').strip()
    fecha_hasta  = request.GET.get('fecha_hasta', '').strip()

    if fecha_desde and fecha_desde > hoy:
        fecha_desde = hoy
    if fecha_hasta and fecha_hasta > hoy:
        fecha_hasta = hoy
    if fecha_dia and fecha_dia > hoy:
        fecha_dia = hoy

    efectivo_desde = ''
    efectivo_hasta = ''

    if filtro_fecha == 'hoy':
        efectivo_desde = efectivo_hasta = hoy
    elif filtro_fecha == 'futuras':
        efectivo_desde = hoy
    elif filtro_fecha == 'pasadas':
        efectivo_hasta = (hoy_date - timedelta(days=1)).isoformat()
    elif filtro_fecha == 'dia' and fecha_dia:
        efectivo_desde = efectivo_hasta = fecha_dia
    elif filtro_fecha == 'mes' and fecha_mes:
        try:
            anio, mes = (int(parte) for parte in fecha_mes.split('-'))
            primer_dia = date(anio, mes, 1)
            ultimo_dia = date(anio, mes, calendar.monthrange(anio, mes)[1])
            efectivo_desde = primer_dia.isoformat()
            efectivo_hasta = min(ultimo_dia.isoformat(), hoy) if ultimo_dia.isoformat() > hoy else ultimo_dia.isoformat()
        except (ValueError, TypeError):
            pass
    elif filtro_fecha == 'rango':
        efectivo_desde = fecha_desde
        efectivo_hasta = fecha_hasta
    # filtro_fecha == '' (Todas las fechas) -> sin límites

    return {
        'filtro_fecha': filtro_fecha,
        'fecha_dia': fecha_dia,
        'fecha_mes': fecha_mes,
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        'efectivo_desde': efectivo_desde,
        'efectivo_hasta': efectivo_hasta,
    }


def _pagos_filtrados(request):
    """Aplica la búsqueda por texto (orden/cliente/referencia) y el filtro de
    fecha resuelto por _resolver_filtro_fecha a la consulta de pagos."""
    q_pago = request.GET.get('q_pago', '').strip()
    filtro = _resolver_filtro_fecha(request)

    qs = Pago.objects.select_related('pedido', 'pedido__cliente').order_by('-fecha_pago')
    if q_pago:
        qs = qs.filter(
            Q(pedido__numero_orden__icontains=q_pago) |
            Q(pedido__cliente__nombre_completo__icontains=q_pago) |
            Q(referencia__icontains=q_pago)
        )
    if filtro['efectivo_desde']:
        qs = qs.filter(fecha_pago__date__gte=filtro['efectivo_desde'])
    if filtro['efectivo_hasta']:
        qs = qs.filter(fecha_pago__date__lte=filtro['efectivo_hasta'])
    return qs, filtro, q_pago


def _paginar_pagos(request, pagos_qs, filtro, q_pago, por_pagina=10):
    """Pagina los pagos registrados (10 por página).
    Usa el parámetro 'page' y conserva la pestaña 'lista', la búsqueda y el
    filtro de fechas al cambiar de página."""
    paginator = Paginator(pagos_qs, por_pagina)
    page_obj  = paginator.get_page(request.GET.get('page'))
    paginas = [
        {'num': p, 'puntos': p == paginator.ELLIPSIS}
        for p in paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)
    ]
    qs_filtros = urlencode({
        'tab': 'lista',
        'q_pago': q_pago,
        'filtro_fecha': filtro['filtro_fecha'],
        'fecha_dia': filtro['fecha_dia'],
        'fecha_mes': filtro['fecha_mes'],
        'fecha_desde': filtro['fecha_desde'],
        'fecha_hasta': filtro['fecha_hasta'],
    })
    return page_obj, paginas, qs_filtros


def _agrupar_pagos_por_fecha(pagos_pagina):
    """Agrupa por día los pagos de la página actual."""
    pagos_por_fecha = []
    for fecha, grupo in groupby(list(pagos_pagina), key=lambda p: p.fecha_pago.date()):
        items = list(grupo)
        pagos_por_fecha.append({
            'fecha': fecha,
            'pagos': items,
            'total': sum(p.monto for p in items),
            'count': len(items),
        })
    return pagos_por_fecha


def _cajas_filtradas(request):
    """Filtra las cajas por UNA fecha (c_fecha), usando la fecha de apertura.
    Nunca permite fechas futuras y ignora valores con formato inválido."""
    hoy = timezone.localdate()
    c_fecha = request.GET.get('c_fecha', '').strip()

    if c_fecha:
        try:
            fecha = date.fromisoformat(c_fecha)
        except ValueError:
            fecha = None
        if fecha is None:
            c_fecha = ''
        elif fecha > hoy:
            fecha = hoy
            c_fecha = hoy.isoformat()
    else:
        fecha = None

    qs = Caja.objects.select_related('cajero').order_by('fecha_apertura')
    if fecha:
        qs = qs.filter(fecha_apertura__date=fecha)
    return qs, c_fecha


def _paginar_cajas(request, por_pagina=10):
    """Pagina las cajas registradas (10 por página).
    Usa el parámetro 'caja_page' para no chocar con las otras listas de la
    misma pantalla, y conserva la pestaña y el filtro de fecha."""
    cajas_qs, c_fecha = _cajas_filtradas(request)
    paginator = Paginator(cajas_qs, por_pagina)
    page_obj  = paginator.get_page(request.GET.get('caja_page'))
    paginas = [
        {'num': p, 'puntos': p == paginator.ELLIPSIS}
        for p in paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)
    ]
    qs_filtros = urlencode({
        'tab': 'consultar-caja',
        'c_fecha': c_fecha,
    })
    return page_obj, paginas, qs_filtros, c_fecha


def _resolver_filtro_fecha_ordenes(request):
    """Mismo esquema de filtro de fechas que _resolver_filtro_fecha, pero con
    prefijo 'op_' para no chocar con el filtro de Pagos en la misma página."""
    hoy_date = timezone.localdate()
    hoy = hoy_date.isoformat()

    filtro_fecha = request.GET.get('op_filtro_fecha', '').strip()
    fecha_dia    = request.GET.get('op_fecha_dia', '').strip()
    fecha_mes    = request.GET.get('op_fecha_mes', '').strip()
    fecha_desde  = request.GET.get('op_fecha_desde', '').strip()
    fecha_hasta  = request.GET.get('op_fecha_hasta', '').strip()

    if fecha_desde and fecha_desde > hoy:
        fecha_desde = hoy
    if fecha_hasta and fecha_hasta > hoy:
        fecha_hasta = hoy
    if fecha_dia and fecha_dia > hoy:
        fecha_dia = hoy

    efectivo_desde = ''
    efectivo_hasta = ''

    if filtro_fecha == 'hoy':
        efectivo_desde = efectivo_hasta = hoy
    elif filtro_fecha == 'futuras':
        efectivo_desde = hoy
    elif filtro_fecha == 'pasadas':
        efectivo_hasta = (hoy_date - timedelta(days=1)).isoformat()
    elif filtro_fecha == 'dia' and fecha_dia:
        efectivo_desde = efectivo_hasta = fecha_dia
    elif filtro_fecha == 'mes' and fecha_mes:
        try:
            anio, mes = (int(parte) for parte in fecha_mes.split('-'))
            primer_dia = date(anio, mes, 1)
            ultimo_dia = date(anio, mes, calendar.monthrange(anio, mes)[1])
            efectivo_desde = primer_dia.isoformat()
            efectivo_hasta = min(ultimo_dia.isoformat(), hoy) if ultimo_dia.isoformat() > hoy else ultimo_dia.isoformat()
        except (ValueError, TypeError):
            pass
    elif filtro_fecha == 'rango':
        efectivo_desde = fecha_desde
        efectivo_hasta = fecha_hasta

    return {
        'op_filtro_fecha': filtro_fecha,
        'op_fecha_dia': fecha_dia,
        'op_fecha_mes': fecha_mes,
        'op_fecha_desde': fecha_desde,
        'op_fecha_hasta': fecha_hasta,
        'efectivo_desde': efectivo_desde,
        'efectivo_hasta': efectivo_hasta,
    }


def _ordenes_filtradas(request):
    """Aplica el filtro de fechas op_* a las órdenes sin pago."""
    filtro = _resolver_filtro_fecha_ordenes(request)

    qs = Pedido.objects.exclude(estado='PAGADO').select_related('cliente', 'mesa').order_by('-fecha_creacion')
    if filtro['efectivo_desde']:
        qs = qs.filter(fecha_creacion__date__gte=filtro['efectivo_desde'])
    if filtro['efectivo_hasta']:
        qs = qs.filter(fecha_creacion__date__lte=filtro['efectivo_hasta'])
    return qs, filtro


def _paginar_ordenes(request, ordenes_qs, filtro_ordenes, por_pagina=10):
    """Pagina las órdenes pendientes de pago (10 por página).
    Usa el parámetro 'op_page' para no chocar con otras listas de la misma pantalla,
    y conserva el filtro de fechas op_* al cambiar de página."""
    paginator = Paginator(ordenes_qs, por_pagina)
    page_obj  = paginator.get_page(request.GET.get('op_page'))
    paginas = [
        {'num': p, 'puntos': p == paginator.ELLIPSIS}
        for p in paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)
    ]
    qs_filtros = urlencode({
        'tab': 'pendientes',
        'op_filtro_fecha': filtro_ordenes['op_filtro_fecha'],
        'op_fecha_dia': filtro_ordenes['op_fecha_dia'],
        'op_fecha_mes': filtro_ordenes['op_fecha_mes'],
        'op_fecha_desde': filtro_ordenes['op_fecha_desde'],
        'op_fecha_hasta': filtro_ordenes['op_fecha_hasta'],
    })
    return page_obj, paginas, qs_filtros


def _rango_texto(request):
    """Describe en texto legible el rango de fechas aplicado a los pagos,
    para mostrarlo en el encabezado del PDF/impresión."""
    _qs, filtro, _q_pago = _pagos_filtrados(request)
    filtro_fecha = filtro['filtro_fecha']

    etiquetas = {
        '': 'Todas las fechas',
        'hoy': 'Hoy',
        'futuras': 'Próximas',
        'pasadas': 'Pasadas',
    }

    if filtro_fecha in etiquetas:
        return etiquetas[filtro_fecha]
    elif filtro_fecha == 'dia' and filtro['fecha_dia']:
        return f"Día {filtro['fecha_dia']}"
    elif filtro_fecha == 'mes' and filtro['fecha_mes']:
        return f"Mes {filtro['fecha_mes']}"
    elif filtro_fecha == 'rango':
        desde = filtro['fecha_desde'] or '—'
        hasta = filtro['fecha_hasta'] or '—'
        return f"Del {desde} al {hasta}"
    return 'Todas las fechas'


@login_required
def pago_dashboard(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    form_apertura = CajaForm()
    form = PagoForm()

    caja_activa = Caja.objects.filter(estado='ABIERTA').first()

    if request.method == 'POST':
        action = request.POST.get('action', '')

        if action == 'abrir_caja':
            if caja_activa:
                messages.error(
                    request,
                    f'Ya hay una caja abierta (Caja #{caja_activa.numero} — {caja_activa.cajero}. '
                    f'Debes cerrarla antes de abrir una nueva.'
                )
                return redirect('pago:dashboard')
            form_apertura = CajaForm(request.POST)
            if form_apertura.is_valid():
                apertura = form_apertura.save(commit=False)
                apertura.estado = 'ABIERTA'
                apertura.save()
                messages.success(request, ' Caja abierta correctamente.')
                return redirect('pago:dashboard')
            else:
                for error in form_apertura.non_field_errors():
                    messages.error(request, f' {error}')
                messages.error(request, ' Revisa los campos e intenta de nuevo.')

        elif action == 'cerrar_caja':
            caja_id = request.POST.get('caja_id')
            try:
                caja = Caja.objects.get(pk=caja_id, estado='ABIERTA')
                caja.estado = 'CERRADA'
                caja.fecha_cierre = timezone.now()
                caja.save()
                messages.success(request, ' Caja cerrada correctamente.')
            except Caja.DoesNotExist:
                messages.error(request, ' No se encontró la caja o ya está cerrada.')
            return redirect('pago:dashboard')

        elif action == 'editar_caja':
            caja_id       = request.POST.get('caja_id')
            observaciones = request.POST.get('observaciones', '').strip()
            try:
                caja = Caja.objects.get(pk=caja_id)
                caja.observaciones = observaciones
                caja.save()
                return JsonResponse({
                    'ok': True,
                    'observaciones': caja.observaciones or '—',
                })
            except Exception as e:
                return JsonResponse({'ok': False, 'error': str(e)}, status=400)

        else:
            post_data = request.POST.copy()
            pedido_id  = post_data.get('pedido')
            if pedido_id:
                try:
                    pedido = Pedido.objects.get(pk=pedido_id)
                    post_data['monto'] = pedido.total
                except Pedido.DoesNotExist:
                    pass
            # Se pasa request.FILES para que llegue el baucher
            form = PagoForm(post_data, request.FILES)
            if form.is_valid():
                pago = form.save(commit=False)
                if caja_activa:
                    pago.caja = caja_activa
                    pago.cajero = request.user          # ★ NUEVO: quién cobró
                    pago.save()
                    pago.pedido.estado = 'PAGADO'
                    pago.pedido.save()
                    # Al pagar, se abre el recibo del pago
                    return redirect('pago:recibo', pk=pago.pk)
                else:
                    messages.error(request, ' No puedes registrar pagos sin una caja abierta.')
                return redirect('pago:dashboard')

    ordenes_sin_pago, filtro_ordenes = _ordenes_filtradas(request)
    ordenes_pagina, op_paginas, op_qs_filtros = _paginar_ordenes(request, ordenes_sin_pago, filtro_ordenes)

    # ★ PAGINACIÓN DE PAGOS REGISTRADOS
    pagos_qs, filtro, q_pago = _pagos_filtrados(request)
    pagos_page, pagos_paginas, pagos_qs_filtros = _paginar_pagos(request, pagos_qs, filtro, q_pago)
    pagos_por_fecha = _agrupar_pagos_por_fecha(pagos_page)
    total_pagos = pagos_page.paginator.count
    monto_total = pagos_qs.aggregate(t=Sum('monto'))['t'] or 0

    # ★ PAGINACIÓN DE CAJAS REGISTRADAS
    cajas_page, cajas_paginas, cajas_qs_filtros, c_fecha = _paginar_cajas(request)

    context = {
        'form':             form,
        'form_apertura':    form_apertura,
        'pagos_por_fecha':  pagos_por_fecha,
        'pagos_page':       pagos_page,
        'pagos_paginas':    pagos_paginas,
        'pagos_qs_filtros': pagos_qs_filtros,
        'ordenes_sin_pago': ordenes_sin_pago,
        'ordenes_pagina':    ordenes_pagina,
        'op_paginas':        op_paginas,
        'op_qs_filtros':     op_qs_filtros,
        'total_pagos':      total_pagos,
        'pagos_aprobados':  total_pagos,
        'pagos_pendientes': 0,
        'monto_total':      monto_total,
        'nombre':           request.user.get_full_name() or request.user.username,
        'cajas':            cajas_page,
        'cajas_page':       cajas_page,
        'cajas_paginas':    cajas_paginas,
        'cajas_qs_filtros': cajas_qs_filtros,
        'c_fecha':          c_fecha,
        'tab_activo':       request.GET.get('tab', 'pendientes'),
        'caja_activa':      caja_activa,
        'q_pago':           q_pago,
        'filtro_fecha':     filtro['filtro_fecha'],
        'fecha_dia':        filtro['fecha_dia'],
        'fecha_mes':        filtro['fecha_mes'],
        'fecha_desde':      filtro['fecha_desde'],
        'fecha_hasta':      filtro['fecha_hasta'],
        'hoy':              timezone.localdate().isoformat(),
        'hoy_mes':          timezone.localdate().strftime('%Y-%m'),
        'op_filtro_fecha':  filtro_ordenes['op_filtro_fecha'],
        'op_fecha_dia':     filtro_ordenes['op_fecha_dia'],
        'op_fecha_mes':     filtro_ordenes['op_fecha_mes'],
        'op_fecha_desde':   filtro_ordenes['op_fecha_desde'],
        'op_fecha_hasta':   filtro_ordenes['op_fecha_hasta'],
    }
    return render(request, 'pago/dashboard.html', context)


@login_required
def pago_editar(request, pk):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pago = get_object_or_404(Pago, pk=pk)
    # Se pasa request.FILES para poder subir/cambiar el baucher
    form = PagoForm(request.POST or None, request.FILES or None, instance=pago)
    if form.is_valid():
        form.save()
        messages.success(request, ' Pago actualizado.')
        return redirect('pago:dashboard')
    context = {
        'form':   form,
        'pago':   pago,
        'nombre': request.user.get_full_name() or request.user.username,
    }
    return render(request, 'pago/form.html', context)


@login_required
def pago_eliminar(request, pk):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pago = get_object_or_404(Pago, pk=pk)
    if request.method == 'POST':
        pago.delete()
        messages.success(request, ' Pago eliminado.')
    return redirect('pago:dashboard')


@login_required
def caja_detalle(request, pk):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    caja_seleccionada = get_object_or_404(Caja, pk=pk)
    pagos_caja = Pago.objects.filter(caja=caja_seleccionada).select_related('pedido').order_by('-fecha_pago')

    total_ingresos   = pagos_caja.aggregate(t=Sum('monto'))['t'] or 0
    total_pendientes = 0

    form_apertura = CajaForm()
    form = PagoForm()

    ordenes_sin_pago, filtro_ordenes = _ordenes_filtradas(request)
    ordenes_pagina, op_paginas, op_qs_filtros = _paginar_ordenes(request, ordenes_sin_pago, filtro_ordenes)

    # ★ PAGINACIÓN DE PAGOS REGISTRADOS
    pagos_qs, filtro, q_pago = _pagos_filtrados(request)
    pagos_page, pagos_paginas, pagos_qs_filtros = _paginar_pagos(request, pagos_qs, filtro, q_pago)
    pagos_por_fecha = _agrupar_pagos_por_fecha(pagos_page)
    total_pagos = pagos_page.paginator.count
    monto_total = pagos_qs.aggregate(t=Sum('monto'))['t'] or 0

    # ★ PAGINACIÓN DE CAJAS REGISTRADAS
    cajas_page, cajas_paginas, cajas_qs_filtros, c_fecha = _paginar_cajas(request)

    context = {
        'form':               form,
        'form_apertura':      form_apertura,
        'pagos_por_fecha':    pagos_por_fecha,
        'pagos_page':         pagos_page,
        'pagos_paginas':      pagos_paginas,
        'pagos_qs_filtros':   pagos_qs_filtros,
        'ordenes_sin_pago':   ordenes_sin_pago,
        'ordenes_pagina':    ordenes_pagina,
        'op_paginas':        op_paginas,
        'op_qs_filtros':     op_qs_filtros,
        'total_pagos':        total_pagos,
        'pagos_aprobados':    total_pagos,
        'pagos_pendientes':   0,
        'monto_total':        monto_total,
        'nombre':             request.user.get_full_name() or request.user.username,
        'cajas':              cajas_page,
        'cajas_page':         cajas_page,
        'cajas_paginas':      cajas_paginas,
        'cajas_qs_filtros':   cajas_qs_filtros,
        'c_fecha':            c_fecha,
        'caja_seleccionada':  caja_seleccionada,
        'pagos_caja':         pagos_caja,
        'total_ingresos':     total_ingresos,
        'total_pendientes':   total_pendientes,
        'monto_inicial_fmt':    _pesos(caja_seleccionada.monto_inicial),
        'total_ingresos_fmt':   _pesos(total_ingresos),
        'total_pendientes_fmt': _pesos(total_pendientes),
        'saldo_final_fmt':      _pesos(caja_seleccionada.monto_inicial + total_ingresos),
        'saldo_final':        caja_seleccionada.monto_inicial + total_ingresos,
        'tab_activo':         'detalle-caja',
        'caja_activa':        Caja.objects.filter(estado='ABIERTA').first(),
        'q_pago':             q_pago,
        'filtro_fecha':       filtro['filtro_fecha'],
        'fecha_dia':          filtro['fecha_dia'],
        'fecha_mes':          filtro['fecha_mes'],
        'fecha_desde':        filtro['fecha_desde'],
        'fecha_hasta':        filtro['fecha_hasta'],
        'hoy':                timezone.localdate().isoformat(),
        'hoy_mes':            timezone.localdate().strftime('%Y-%m'),
        'op_filtro_fecha':    filtro_ordenes['op_filtro_fecha'],
        'op_fecha_dia':       filtro_ordenes['op_fecha_dia'],
        'op_fecha_mes':       filtro_ordenes['op_fecha_mes'],
        'op_fecha_desde':     filtro_ordenes['op_fecha_desde'],
        'op_fecha_hasta':     filtro_ordenes['op_fecha_hasta'],
    }
    return render(request, 'pago/dashboard.html', context)


# ── RECIBO ──────────────────────────────────────────────────────────

@login_required
def pago_recibo(request, pk):
    """Recibo imprimible (tirilla) con datos del asadero y del cliente."""
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pago = get_object_or_404(
        Pago.objects.select_related(
            'pedido', 'pedido__cliente', 'pedido__mesa', 'pedido__mesero',
            'caja', 'caja__cajero', 'cajero'
        ),
        pk=pk,
    )
    return render(request, 'pago/recibo.html', {
        'pago':    pago,
        'pedido':  pago.pedido,
        'cliente': pago.pedido.cliente,
        'asadero': ASADERO,
    })

@login_required
def recibos_lista(request):
    """Lista de todos los recibos (pagos) con búsqueda y filtro de fechas."""
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pagos_qs, filtro, q_pago = _pagos_filtrados(request)
    # ★ El recibo N° 1 siempre arriba: orden ascendente por número de recibo
    pagos_qs = pagos_qs.order_by('numero_recibo', 'pk')
    # ★ PAGINACIÓN DE RECIBOS: 10 por página
    paginator = Paginator(pagos_qs, 10)
    page_obj  = paginator.get_page(request.GET.get('page'))
    paginas = [
        {'num': p, 'puntos': p == paginator.ELLIPSIS}
        for p in paginator.get_elided_page_range(page_obj.number, on_each_side=1, on_ends=1)
    ]
    qs_filtros = urlencode({
        'q_pago': q_pago,
        'filtro_fecha': 'rango',
        'fecha_desde': filtro['fecha_desde'],
        'fecha_hasta': filtro['fecha_hasta'],
    })

    return render(request, 'pago/lista_recibos.html', {
        'pagos':       page_obj,
        'page_obj':    page_obj,
        'paginas':     paginas,
        'qs_filtros':  qs_filtros,
        'total_recibos': paginator.count,
        'total':       pagos_qs.aggregate(t=Sum('monto'))['t'] or 0,
        'q_pago':      q_pago,
        'fecha_desde': filtro['fecha_desde'],
        'fecha_hasta': filtro['fecha_hasta'],
        'hoy':         timezone.localdate().isoformat(),
        'nombre':      request.user.get_full_name() or request.user.username,
    })


# ── VENTAS POR MES ──────────────────────────────────────────────────

MESES_ES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio',
            'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']

# Un mes es "Buena" si vende 10 % o más sobre el promedio mensual del año
# y "Baja" si vende 10 % o más por debajo; en medio es "Regular".
UMBRAL_VENTAS = Decimal('0.10')


def _ventas_por_mes(anio, hoy):
    """Resumen de ventas (suma de pagos) de cada mes de un año."""
    filas = (
        Pago.objects.filter(fecha_pago__year=anio)
        .annotate(mes=ExtractMonth('fecha_pago'))
        .values('mes')
        .annotate(total=Sum('monto'), cantidad=Count('id'))
    )
    por_mes = {f['mes']: f for f in filas}
    ultimo_mes = hoy.month if anio == hoy.year else 12

    meses = []
    for n in range(1, ultimo_mes + 1):
        f = por_mes.get(n)
        total = (f['total'] if f else None) or Decimal('0')
        cantidad = f['cantidad'] if f else 0
        meses.append({
            'numero': n,
            'nombre': MESES_ES[n - 1],
            'abrev': MESES_ES[n - 1][:3],
            'total': total,
            'cantidad': cantidad,
            'ticket': (total / cantidad) if cantidad else Decimal('0'),
            'en_curso': anio == hoy.year and n == hoy.month,
        })

    # El promedio usa solo meses terminados que tuvieron ventas.
    base = [m['total'] for m in meses if m['total'] > 0 and not m['en_curso']]
    promedio = (sum(base) / len(base)) if base else Decimal('0')

    anterior = None
    for m in meses:
        if m['en_curso']:
            m['estado'], m['estado_txt'] = 'curso', 'En curso'
        elif m['total'] <= 0:
            m['estado'], m['estado_txt'] = 'sin', 'Sin ventas'
        elif promedio and m['total'] >= promedio * (1 + UMBRAL_VENTAS):
            m['estado'], m['estado_txt'] = 'buena', 'Buena'
        elif promedio and m['total'] <= promedio * (1 - UMBRAL_VENTAS):
            m['estado'], m['estado_txt'] = 'baja', 'Baja'
        else:
            m['estado'], m['estado_txt'] = 'regular', 'Regular'

        # Cambio contra el mes anterior: en porcentaje y en pesos.
        # Solo se calcula si este mes y el anterior tuvieron ventas.
        m['variacion'] = None
        m['diferencia_fmt'] = ''
        m['var_nota'] = ''
        m['var_detalle'] = ''
        if m['total'] > 0:
            if anterior is None:
                m['var_nota'] = 'Sin comparación'
                m['var_detalle'] = 'Es el primer mes del año, no hay un mes anterior con el cual comparar.'
            elif anterior['total'] <= 0:
                m['var_nota'] = 'Sin comparación'
                m['var_detalle'] = 'El mes anterior no tuvo ventas, no hay con qué comparar.'
            else:
                dif = m['total'] - anterior['total']
                m['variacion'] = (dif / anterior['total'] * 100).quantize(Decimal('0.1'))
                m['diferencia_fmt'] = ('+' if dif >= 0 else '-') + '$' + _pesos(abs(dif))
        anterior = m

    cerrados = [m for m in meses if m['total'] > 0 and not m['en_curso']]
    maximo = max([m['total'] for m in meses] or [Decimal('0')])
    for m in meses:
        m['altura'] = float(m['total'] / maximo * 100) if maximo else 0
        m['total_fmt'] = _pesos(m['total'])
        m['ticket_fmt'] = _pesos(m['ticket'])
    return {
        'meses': meses,
        'total_anio': sum((m['total'] for m in meses), Decimal('0')),
        'promedio': promedio,
        'linea_promedio': float(promedio / maximo * 100) if maximo else 0,
        'mejor': max(cerrados, key=lambda m: m['total']) if cerrados else None,
        'peor': min(cerrados, key=lambda m: m['total']) if cerrados else None,
        'total_pagos': sum(m['cantidad'] for m in meses),
    }


@login_required
def ventas_mensuales(request):
    """Cuánto se vendió cada mes y si fue un mes bueno, regular o bajo."""
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    hoy = timezone.localdate()
    anios = sorted({d.year for d in Pago.objects.dates('fecha_pago', 'year')}, reverse=True)
    if hoy.year not in anios:
        anios.insert(0, hoy.year)

    try:
        anio = int(request.GET.get('anio', hoy.year))
    except (TypeError, ValueError):
        anio = hoy.year
    if anio not in anios:
        anio = hoy.year

    datos = _ventas_por_mes(anio, hoy)
    return render(request, 'pago/ventas_mensuales.html', {
        'anio':   anio,
        'anios':  anios,
        'umbral': int(UMBRAL_VENTAS * 100),
        'total_anio_fmt': _pesos(datos['total_anio']),
        'promedio_fmt':   _pesos(datos['promedio']),
        'nombre': request.user.get_full_name() or request.user.username,
        **datos,
    })


# ── REPORTES DE VENTAS POR MES (PDF, Excel e Imprimir) ──────────────

def _datos_reporte_ventas(request):
    """Año pedido en la URL (?anio=) y su resumen mensual. Si el año no es
    válido, se usa el año actual (igual que la pantalla de ventas por mes)."""
    hoy = timezone.localdate()
    anios = {d.year for d in Pago.objects.dates('fecha_pago', 'year')} | {hoy.year}
    try:
        anio = int(request.GET.get('anio', hoy.year))
    except (TypeError, ValueError):
        anio = hoy.year
    if anio not in anios:
        anio = hoy.year
    datos = _ventas_por_mes(anio, hoy)
    datos['anio'] = anio
    datos['ticket_anio'] = (datos['total_anio'] / datos['total_pagos']) if datos['total_pagos'] else Decimal('0')
    return datos


def _variacion_texto(m):
    """Variación contra el mes anterior en texto plano: '+20,5 % (+$18.000)'."""
    if m['variacion'] is not None:
        pct = f"{m['variacion']:+.1f}".replace('.', ',')
        return f"{pct} % ({m['diferencia_fmt']})"
    if m['var_nota']:
        return m['var_nota']
    return '—'


def _resumen_ventas_texto(datos):
    """Una línea con promedio, mejor y peor mes (para PDF e impresión)."""
    partes = [f"Promedio mensual: ${_pesos(datos['promedio'])}"]
    if datos['mejor']:
        partes.append(f"Mejor mes: {datos['mejor']['nombre']} (${datos['mejor']['total_fmt']})")
    if datos['peor']:
        partes.append(f"Mes más bajo: {datos['peor']['nombre']} (${datos['peor']['total_fmt']})")
    return ' · '.join(partes)


NOTA_VENTAS = (
    'Las ventas son la suma de los pagos registrados en cada mes. Un mes es Buena si vendió '
    f'{int(UMBRAL_VENTAS * 100)} % o más por encima del promedio mensual del año, Baja si vendió '
    f'{int(UMBRAL_VENTAS * 100)} % o más por debajo, y Regular en los demás casos. '
    'El mes en curso no se califica hasta que termine.'
)


@login_required
def ventas_exportar_excel(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    datos = _datos_reporte_ventas(request)
    filas = [[m['nombre'], m['total'], m['cantidad'],
              m['ticket'] if m['cantidad'] else None,
              _variacion_texto(m), m['estado_txt']] for m in datos['meses']]
    filas.append([f"Total {datos['anio']}", datos['total_anio'], datos['total_pagos'],
                  datos['ticket_anio'] if datos['total_pagos'] else None, '', ''])
    return _respuesta_excel(
        f"Ventas por mes {datos['anio']}", f"ventas_por_mes_{datos['anio']}.xlsx",
        ['Mes', 'Ventas', 'Pagos', 'Pago promedio', 'Variación', 'Resultado'],
        filas, [16, 16, 10, 16, 26, 14], cols_dinero=(1, 3))


@login_required
def ventas_exportar_pdf(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

    datos = _datos_reporte_ventas(request)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="ventas_por_mes_{datos["anio"]}.pdf"'
    doc = SimpleDocTemplate(
        response, pagesize=landscape(A4),
        leftMargin=1*cm, rightMargin=1*cm, topMargin=1.5*cm, bottomMargin=1.5*cm,
    )

    elementos = encabezado_reporte(f"Ventas por mes — {datos['anio']}")
    normal = getSampleStyleSheet()['Normal']
    estilo_resumen = ParagraphStyle('ResumenVentas', parent=normal, fontSize=9,
                                    textColor=colors.HexColor('#555555'), leftIndent=0.5*cm, spaceBefore=4)
    elementos.insert(1, Paragraph(_resumen_ventas_texto(datos), estilo_resumen))

    tabla_datos = [['Mes', 'Ventas', 'Pagos', 'Pago promedio', 'Variación', 'Resultado']]
    for m in datos['meses']:
        tabla_datos.append([
            m['nombre'], f"${m['total_fmt']}", str(m['cantidad']),
            f"${m['ticket_fmt']}" if m['cantidad'] else '—',
            _variacion_texto(m), m['estado_txt'],
        ])
    tabla_datos.append([f"Total {datos['anio']}", f"${_pesos(datos['total_anio'])}", str(datos['total_pagos']),
                        f"${_pesos(datos['ticket_anio'])}" if datos['total_pagos'] else '—', '', ''])

    tabla = Table(tabla_datos, colWidths=[4.5*cm, 5*cm, 3.5*cm, 4.5*cm, 5.7*cm, 3.5*cm], repeatRows=1)
    estilo = [
        ('BACKGROUND',     (0, 0), (-1, 0),  colors.HexColor('#C0392B')),
        ('TEXTCOLOR',      (0, 0), (-1, 0),  colors.HexColor('#F5ECD7')),
        ('FONTNAME',       (0, 0), (-1, 0),  'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0),  9),
        ('FONTSIZE',       (0, 1), (-1, -1), 8),
        ('ALIGN',          (1, 1), (1, -1),  'RIGHT'),
        ('ALIGN',          (3, 1), (3, -1),  'RIGHT'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.HexColor('#FDF7EC'), colors.HexColor('#EDE3C8')]),
        ('GRID',           (0, 0), (-1, -1), 0.5, colors.HexColor('#D4C4A0')),
        ('VALIGN',         (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING',     (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 5),
        ('LEFTPADDING',    (0, 0), (-1, -1), 5),
        ('RIGHTPADDING',   (0, 0), (-1, -1), 5),
        ('FONTNAME',       (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('BACKGROUND',     (0, -1), (-1, -1), colors.HexColor('#F5ECD7')),
    ]
    colores = {'buena': '#1E7A45', 'baja': '#B03226', 'regular': '#856404',
               'curso': '#3d5666', 'sin': '#6B5A3E'}
    for i, m in enumerate(datos['meses'], start=1):
        estilo.append(('TEXTCOLOR', (5, i), (5, i), colors.HexColor(colores[m['estado']])))
        estilo.append(('FONTNAME',  (5, i), (5, i), 'Helvetica-Bold'))
    tabla.setStyle(TableStyle(estilo))
    elementos.append(tabla)

    estilo_nota = ParagraphStyle('NotaVentas', parent=normal, fontSize=8,
                                 textColor=colors.HexColor('#555555'), spaceBefore=10)
    elementos.append(Paragraph(NOTA_VENTAS, estilo_nota))
    doc.build(elementos)
    return response


@login_required
def ventas_imprimir(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    datos = _datos_reporte_ventas(request)
    for m in datos['meses']:
        m['variacion_texto'] = _variacion_texto(m)
    return render(request, 'pago/ventas_imprimir.html', {
        **datos,
        'ahora':          timezone.now(),
        'resumen':        _resumen_ventas_texto(datos),
        'nota':           NOTA_VENTAS,
        'total_anio_fmt': _pesos(datos['total_anio']),
        'ticket_anio_fmt': _pesos(datos['ticket_anio']),
    })


# ── REPORTES ────────────────────────────────────────────────────────

def _pagos_reporte_queryset(request=None):
    if request is None:
        return Pago.objects.select_related('pedido', 'pedido__cliente').order_by('-fecha_pago')
    qs, _filtro, _q_pago = _pagos_filtrados(request)
    return qs


@login_required
def pagos_exportar_excel(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pagos = _pagos_reporte_queryset(request)
    filas = []
    for pg in pagos:
        filas.append([
            pg.pedido.numero_orden if pg.pedido else '—',
            pg.pedido.cliente.nombre_completo if pg.pedido and pg.pedido.cliente else '—',
            pg.get_metodo_pago_display(),
            pg.monto,
            pg.referencia or '—',
            'Pagado',
            pg.fecha_pago.strftime('%d/%m/%Y'),
            pg.fecha_pago.strftime('%I:%M %p'),
        ])
    # Mismo encabezado con logo que usa el módulo de pedidos
    return _respuesta_excel(
        'Reporte de Pagos', 'pagos_registrados.xlsx',
        ['Orden', 'Cliente', 'Método', 'Monto', 'Referencia', 'Estado', 'Fecha', 'Hora'],
        filas, [14, 26, 16, 14, 22, 12, 14, 12], cols_dinero=(3,))


@login_required
def pagos_exportar_pdf(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

    pagos = _pagos_reporte_queryset(request)

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="pagos_registrados.pdf"'

    # Mismos márgenes y tamaño de hoja que los PDF de pedidos
    doc = SimpleDocTemplate(
        response, pagesize=landscape(A4),
        leftMargin=1*cm, rightMargin=1*cm, topMargin=1.5*cm, bottomMargin=1.5*cm,
    )

    # Encabezado con logo + título (igual que pedidos) y debajo el rango de fechas
    elementos = encabezado_reporte('Reporte de Pagos')
    estilo_rango = ParagraphStyle('RangoReporte', parent=getSampleStyleSheet()['Normal'],
                                  fontSize=9, textColor=colors.HexColor('#555555'),
                                  leftIndent=0.5*cm, spaceBefore=4)
    elementos.insert(1, Paragraph(f'Rango: {_rango_texto(request)}', estilo_rango))

    datos = [['Orden', 'Cliente', 'Método', 'Monto', 'Referencia', 'Estado', 'Fecha', 'Hora']]
    total = 0
    for pg in pagos:
        total += pg.monto
        datos.append([
            pg.pedido.numero_orden if pg.pedido else '—',
            pg.pedido.cliente.nombre_completo if pg.pedido and pg.pedido.cliente else '—',
            pg.get_metodo_pago_display(),
            f'${pg.monto:,.0f}',
            pg.referencia or '—',
            'Pagado',
            pg.fecha_pago.strftime('%d/%m/%Y'),
            pg.fecha_pago.strftime('%I:%M %p'),
        ])
    datos.append(['', '', 'Total', f'${total:,.0f}', '', '', '', ''])

    tabla = Table(
        datos,
        colWidths=[2.4*cm, 5.6*cm, 3.4*cm, 3.2*cm, 4.6*cm, 2.4*cm, 2.8*cm, 2.3*cm],
        repeatRows=1,
    )
    tabla.setStyle(TableStyle([
        ('BACKGROUND',     (0, 0), (-1, 0),  colors.HexColor('#C0392B')),
        ('TEXTCOLOR',      (0, 0), (-1, 0),  colors.HexColor('#F5ECD7')),
        ('FONTNAME',       (0, 0), (-1, 0),  'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0),  9),
        ('FONTSIZE',       (0, 1), (-1, -1), 8),
        ('ALIGN',          (3, 1), (3, -1),  'RIGHT'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.HexColor('#FDF7EC'), colors.HexColor('#EDE3C8')]),
        ('GRID',           (0, 0), (-1, -1), 0.5, colors.HexColor('#D4C4A0')),
        ('VALIGN',         (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING',     (0, 0), (-1, -1), 5),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 5),
        ('LEFTPADDING',    (0, 0), (-1, -1), 5),
        ('RIGHTPADDING',   (0, 0), (-1, -1), 5),
        ('FONTNAME',       (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('BACKGROUND',     (0, -1), (-1, -1), colors.HexColor('#F5ECD7')),
    ]))
    elementos.append(tabla)
    doc.build(elementos)
    return response


@login_required
def pagos_imprimir(request):
    if _solo_cajero_admin(request):
        return render(request, 'usuarios/login.html', {'vista': 'sin_permisos'})

    pagos = _pagos_reporte_queryset(request)
    return render(request, 'pago/pagos_imprimir.html', {
        'pagos':  pagos,
        'ahora':  timezone.now(),
        'rango':  _rango_texto(request),
        'total':  pagos.aggregate(t=Sum('monto'))['t'] or 0,
    })