# =========================================================
# IMPORTS
# =========================================================
import os
import re
import io
import json
import difflib
import logging
import subprocess
import datetime
import calendar
import requests
import uuid

from groq import Groq
from decimal import Decimal, InvalidOperation
from datetime import date, timedelta

from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.http import JsonResponse, HttpResponse, Http404
from django.views.decorators.http import require_http_methods
from django.db.models import Sum
from django.db import transaction
from django.utils import timezone
from django.middleware.csrf import get_token
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils.dateparse import parse_date
from django.conf import settings

from .models import Customer, MilkEntry, Payment, OfflineMutation, PRICE_PER_LITRE
from .forms import MilkEntryForm, CustomerForm, PaymentForm
from .pdf_generation import generate_bill_pdf

# Module-level logger — replaces flat-file ai_audit_log.txt
logger = logging.getLogger(__name__)


# =========================================================
# PWA HELPERS
# =========================================================

def _static_text(rel_path):
    """
    Read a text file from the static folders.
    Uses Django's static finders first (works with STATICFILES_DIRS and app
    static folders), then falls back to BASE_DIR/static/<rel_path>.
    Raises Http404 (instead of a 500) when the file is missing.
    """
    path = finders.find(rel_path)
    if not path:
        fallback = settings.BASE_DIR / "static" / rel_path
        if fallback.exists():
            path = str(fallback)
    if not path:
        logger.warning("Static file not found: %s", rel_path)
        raise Http404(rel_path)
    with open(path, encoding="utf-8") as f:
        return f.read()


def pwa_manifest(request):
    manifest = {
        "name": "Milk Accounts Management",
        "short_name": "Milk Billing",
        "description": "Manage milk customers, entries, payments, and bills.",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#f4f6f9",
        "theme_color": "#1e3c72",
        "icons": [
            {
                "src": "/static/accounts/icons/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable"
            },
            {
                "src": "/static/accounts/icons/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable"
            }
        ]
    }
    return JsonResponse(manifest, content_type="application/manifest+json")


def service_worker(request):
    response = HttpResponse(
        _static_text("accounts/js/service-worker.js"),
        content_type="application/javascript",
    )
    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache"
    return response


@login_required(login_url='login')
@require_http_methods(["GET"])
def offline_data(request):
    customers = list(Customer.objects.order_by('name').values(
        'id', 'name', 'balance_amount', 'updated_at'
    ))
    entries = list(MilkEntry.objects.order_by('date', 'id').values(
        'id', 'customer_id', 'date', 'quantity_ml', 'updated_at'
    ))
    payments = list(Payment.objects.order_by('paid_on', 'id').values(
        'id', 'customer_id', 'amount', 'paid_on', 'note', 'updated_at'
    ))

    for customer in customers:
        customer['balance_amount'] = str(customer['balance_amount'])
        customer['updated_at'] = customer['updated_at'].isoformat() if customer['updated_at'] else None
    for entry in entries:
        entry['date'] = entry['date'].isoformat()
        entry['updated_at'] = entry['updated_at'].isoformat() if entry['updated_at'] else None
    for payment in payments:
        payment['amount'] = str(payment['amount'])
        payment['paid_on'] = payment['paid_on'].isoformat()
        payment['updated_at'] = payment['updated_at'].isoformat() if payment['updated_at'] else None

    response = JsonResponse({
        'user_id': request.user.pk,
        'customers': customers,
        'entries': entries,
        'payments': payments,
        'csrf_token': get_token(request),
        'price_per_litre': str(PRICE_PER_LITRE),
        'fetched_at': timezone.now().isoformat(),
    })
    response["Cache-Control"] = "no-store"
    return response


class OfflineSyncError(Exception):
    def __init__(self, message, status=400):
        self.message = message
        self.status = status


def _offline_decimal(value, label, positive=False):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise OfflineSyncError(f"{label} must be a valid number.") from exc
    if not result.is_finite() or abs(result) > Decimal("99999999.99"):
        raise OfflineSyncError(f"{label} is outside the supported range.")
    if positive and result <= 0:
        raise OfflineSyncError(f"{label} must be greater than zero.")
    return result


def _offline_version_matches(instance, expected):
    actual = instance.updated_at.isoformat() if instance.updated_at else None
    if expected != actual:
        raise OfflineSyncError(
            "This record changed on the server since it was downloaded. "
            "Reload the latest data and reapply this change.",
            status=409,
        )


def _apply_offline_mutation(action, data):
    if not isinstance(data, dict):
        raise OfflineSyncError("Mutation data must be an object.")

    def customer_for(data_key='customer_id'):
        try:
            return Customer.objects.select_for_update().get(pk=int(data[data_key]))
        except (KeyError, TypeError, ValueError, Customer.DoesNotExist) as exc:
            raise OfflineSyncError("The selected customer is no longer available.", 409) from exc

    if action == "customer.create":
        name = str(data.get("name", "")).strip()
        if not name or len(name) > 200:
            raise OfflineSyncError("Customer name is required and must be 200 characters or fewer.")
        customer = Customer.objects.create(
            name=name,
            balance_amount=_offline_decimal(data.get("balance_amount", "0"), "Balance"),
        )
        return {
            "local_id": str(data.get("local_id", "")),
            "id": customer.pk,
            "versions": {"customers": {str(customer.pk): customer.updated_at.isoformat()}},
        }

    if action == "customer.update":
        try:
            customer = Customer.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, Customer.DoesNotExist) as exc:
            raise OfflineSyncError("Customer no longer exists.", 409) from exc
        _offline_version_matches(customer, data.get("expected_updated_at"))
        name = str(data.get("name", "")).strip()
        if not name or len(name) > 200:
            raise OfflineSyncError("Customer name is required and must be 200 characters or fewer.")
        customer.name = name
        customer.balance_amount = _offline_decimal(data.get("balance_amount"), "Balance")
        customer.save()
        return {"versions": {"customers": {str(customer.pk): customer.updated_at.isoformat()}}}

    if action == "customer.delete":
        try:
            customer = Customer.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, Customer.DoesNotExist) as exc:
            raise OfflineSyncError("Customer no longer exists.", 409) from exc
        _offline_version_matches(customer, data.get("expected_updated_at"))
        if customer.milk_entries.exists() or customer.payments.exists():
            raise OfflineSyncError(
                "A customer with milk entries or payments cannot be deleted from offline mode.",
                status=409,
            )
        customer.delete()
        return {"deleted_id": int(data["id"])}

    if action == "entry.create":
        customer = customer_for()
        entry_date = parse_date(str(data.get("date", "")))
        if not entry_date:
            raise OfflineSyncError("Entry date is invalid.")
        quantity_value = str(data.get("quantity_ml", ""))
        if not quantity_value.isdecimal():
            raise OfflineSyncError("Milk quantity must be a whole number.")
        quantity_ml = int(quantity_value)
        if quantity_ml < 0:
            raise OfflineSyncError("Milk quantity cannot be negative.")
        entry = MilkEntry.objects.create(
            customer=customer, date=entry_date, quantity_ml=quantity_ml
        )
        return {
            "local_id": str(data.get("local_id", "")),
            "id": entry.pk,
            "versions": {"entries": {str(entry.pk): entry.updated_at.isoformat()}},
        }

    if action == "entry.update":
        try:
            entry = MilkEntry.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, MilkEntry.DoesNotExist) as exc:
            raise OfflineSyncError("Milk entry no longer exists.", 409) from exc
        _offline_version_matches(entry, data.get("expected_updated_at"))
        entry_date = parse_date(str(data.get("date", "")))
        if not entry_date:
            raise OfflineSyncError("Entry date is invalid.")
        quantity_value = str(data.get("quantity_ml", ""))
        if not quantity_value.isdecimal():
            raise OfflineSyncError("Milk quantity must be a whole number.")
        quantity_ml = int(quantity_value)
        if quantity_ml < 0:
            raise OfflineSyncError("Milk quantity cannot be negative.")
        entry.date = entry_date
        entry.quantity_ml = quantity_ml
        entry.save()
        return {"versions": {"entries": {str(entry.pk): entry.updated_at.isoformat()}}}

    if action == "entry.delete":
        try:
            entry = MilkEntry.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, MilkEntry.DoesNotExist) as exc:
            raise OfflineSyncError("Milk entry no longer exists.", 409) from exc
        _offline_version_matches(entry, data.get("expected_updated_at"))
        entry.delete()
        return {"deleted_id": int(data["id"])}

    if action == "payment.create":
        customer = customer_for()
        amount = _offline_decimal(data.get("amount"), "Payment amount", positive=True)
        paid_on = parse_date(str(data.get("paid_on", "")))
        note = str(data.get("note", "")).strip()
        if not paid_on:
            raise OfflineSyncError("Payment date is invalid.")
        if len(note) > 255:
            raise OfflineSyncError("Payment note must be 255 characters or fewer.")
        payment = Payment.objects.create(
            customer=customer, amount=amount, paid_on=paid_on, note=note
        )
        customer.balance_amount -= amount
        customer.save()
        return {
            "local_id": str(data.get("local_id", "")),
            "id": payment.pk,
            "versions": {
                "payments": {str(payment.pk): payment.updated_at.isoformat()},
                "customers": {str(customer.pk): customer.updated_at.isoformat()},
            },
        }

    if action == "payment.update":
        try:
            payment = Payment.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, Payment.DoesNotExist) as exc:
            raise OfflineSyncError("Payment no longer exists.", 409) from exc
        _offline_version_matches(payment, data.get("expected_updated_at"))
        customer = Customer.objects.select_for_update().get(pk=payment.customer_id)
        amount = _offline_decimal(data.get("amount"), "Payment amount", positive=True)
        paid_on = parse_date(str(data.get("paid_on", "")))
        note = str(data.get("note", "")).strip()
        if not paid_on:
            raise OfflineSyncError("Payment date is invalid.")
        if len(note) > 255:
            raise OfflineSyncError("Payment note must be 255 characters or fewer.")
        customer.balance_amount += payment.amount - amount
        customer.save()
        payment.amount = amount
        payment.paid_on = paid_on
        payment.note = note
        payment.save()
        return {
            "versions": {
                "payments": {str(payment.pk): payment.updated_at.isoformat()},
                "customers": {str(customer.pk): customer.updated_at.isoformat()},
            },
        }

    if action == "payment.delete":
        try:
            payment = Payment.objects.select_for_update().get(pk=int(data["id"]))
        except (KeyError, TypeError, ValueError, Payment.DoesNotExist) as exc:
            raise OfflineSyncError("Payment no longer exists.", 409) from exc
        _offline_version_matches(payment, data.get("expected_updated_at"))
        customer = Customer.objects.select_for_update().get(pk=payment.customer_id)
        customer.balance_amount += payment.amount
        customer.save()
        payment.delete()
        return {
            "deleted_id": int(data["id"]),
            "versions": {"customers": {str(customer.pk): customer.updated_at.isoformat()}},
        }

    raise OfflineSyncError("Unsupported offline operation.")


@login_required(login_url='login')
@require_http_methods(["POST"])
def offline_sync(request):
    try:
        payload = json.loads(request.body)
        mutation_id = uuid.UUID(str(payload.get("mutation_id", "")))
        action = str(payload.get("action", ""))
        data = payload.get("data")
    except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
        return JsonResponse({"error": "Invalid offline mutation request."}, status=400)

    try:
        with transaction.atomic():
            request.user.__class__.objects.select_for_update().get(pk=request.user.pk)
            existing = OfflineMutation.objects.filter(
                user=request.user, mutation_id=mutation_id
            ).first()
            if existing:
                result = existing.response
            else:
                result = _apply_offline_mutation(action, data)
                OfflineMutation.objects.create(
                    user=request.user,
                    mutation_id=mutation_id,
                    response=result,
                )
    except OfflineSyncError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)

    return JsonResponse(result)


@login_required(login_url='login')
def offline_workspace(request):
    return HttpResponse(
        _static_text("accounts/offline.html"),
        content_type="text/html; charset=utf-8",
    )


# =========================================================
# DASHBOARD
# =========================================================

@login_required(login_url='login')
def home(request):
    try:
        total_customers = Customer.objects.count()
        total_ml        = MilkEntry.objects.aggregate(total=Sum('quantity_ml'))['total'] or 0
        total_litres    = round(Decimal(total_ml) / Decimal(1000), 2) if total_ml else Decimal(0)
        total_amount    = round((Decimal(total_ml) / Decimal(1000)) * Decimal(PRICE_PER_LITRE), 2) if total_ml else Decimal(0)
        total_balance   = Customer.objects.aggregate(balance=Sum('balance_amount'))['balance'] or Decimal(0)
        last_entries    = MilkEntry.objects.select_related('customer').order_by('-date')[:10]

        today   = timezone.localdate()
        snoozed = request.session.get('snoozed_overdue', [])
        overdue_customers = []

        for customer in Customer.objects.filter(balance_amount__gt=0):
            if customer.id in snoozed:
                continue
            first_entry = (
                MilkEntry.objects
                .filter(customer=customer)
                .order_by('date')
                .first()
            )
            if not first_entry:
                continue
            age_days = (today - first_entry.date).days
            if age_days >= 90:
                severity = 'critical'
            elif age_days >= 60:
                severity = 'high'
            elif age_days >= 30:
                severity = 'medium'
            else:
                severity = 'low'
            overdue_customers.append({
                'customer':   customer,
                'balance':    round(customer.balance_amount, 2),
                'since_date': first_entry.date,
                'age_days':   age_days,
                'severity':   severity,
                'progress':   min(round((age_days / 90) * 100), 100),
            })

        overdue_customers.sort(key=lambda x: x['age_days'], reverse=True)

        context = {
            'total_customers':   total_customers,
            'total_litres':      total_litres,
            'total_balance':     round(total_balance, 2),
            'total_amount':      total_amount,
            'last_entries':      last_entries,
            'overdue_customers': overdue_customers,
            'overdue_count':     len(overdue_customers),
        }
        return render(request, 'accounts/home.html', context)

    except Exception as e:
        return render(request, 'accounts/home.html', {
            'total_customers':   0,
            'total_litres':      0,
            'total_balance':     0,
            'total_amount':      0,
            'last_entries':      [],
            'overdue_customers': [],
            'overdue_count':     0,
            'error':             str(e),
        })


# =========================================================
# CUSTOMER VIEWS
# =========================================================

@login_required(login_url='login')
def customer_list(request):
    customers = Customer.objects.all()
    for customer in customers:
        total_ml              = MilkEntry.objects.filter(customer=customer).aggregate(total=Sum('quantity_ml'))['total'] or 0
        customer.total_ml     = total_ml
        customer.total_litres = round(Decimal(total_ml) / Decimal(1000), 2) if total_ml else Decimal(0)
    return render(request, 'accounts/customer_list.html', {'customers': customers})


@login_required(login_url='login')
def customer_detail(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)
    entries  = MilkEntry.objects.filter(customer=customer).order_by('-date')

    months_data = {}
    for entry in entries:
        key = (entry.date.year, entry.date.month)
        if key not in months_data:
            months_data[key] = {
                'year':         entry.date.year,
                'month':        entry.date.month,
                'month_name':   entry.date.strftime('%B %Y'),
                'entries':      [],
                'total_ml':     0,
                'total_litres': Decimal(0),
                'total_amount': Decimal(0),
            }
        months_data[key]['entries'].append(entry)
        months_data[key]['total_ml']     += entry.quantity_ml
        months_data[key]['total_amount'] += entry.amount

    for month_key in months_data:
        ml = months_data[month_key]['total_ml']
        months_data[month_key]['total_litres'] = round(Decimal(ml) / Decimal(1000), 2)
        months_data[month_key]['total_amount'] = round(months_data[month_key]['total_amount'], 2)

    sorted_months = sorted(months_data.values(), key=lambda x: (x['year'], x['month']), reverse=True)

    return render(request, 'accounts/customer_detail.html', {
        'customer':      customer,
        'months_data':   sorted_months,
        'total_entries': entries.count(),
    })


@login_required(login_url='login')
@require_http_methods(["GET", "POST"])
def edit_customer(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)
    if request.method == 'POST':
        form = CustomerForm(request.POST, instance=customer)
        if form.is_valid():
            form.save()
            return redirect('accounts:customer_detail', customer_id=customer.id)
    else:
        form = CustomerForm(instance=customer)
    return render(request, 'accounts/customer_form.html', {
        'form': form, 'customer': customer, 'title': 'Edit Customer'
    })


@login_required(login_url='login')
@require_http_methods(["POST"])
def delete_customer(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)
    customer.delete()
    return redirect('accounts:customer_list')


# =========================================================
# MILK ENTRY VIEWS
# =========================================================

ENTRY_TABS = ("manual", "text", "upload", "camera")


def _entry_page(request, tab, form=None, **extra):
    """The single Add Entry page that holds every way of entering milk."""
    return render(request, 'accounts/entry_form.html', {
        'form':       form or MilkEntryForm(),
        'active_tab': tab if tab in ENTRY_TABS else "manual",
        **extra,
    })


def _entry_tab_redirect(tab):
    return redirect(f"{reverse('accounts:add_entry')}?tab={tab}")


@login_required(login_url='login')
@require_http_methods(["GET", "POST"])
def add_entry(request):
    if request.method == 'POST':
        form = MilkEntryForm(request.POST)
        if form.is_valid():
            customer = form.cleaned_data.get('customer')
            new_name = form.cleaned_data.get('customer_name')
            if not customer and new_name:
                customer, _ = Customer.objects.get_or_create(name=new_name.strip())
            if customer:
                MilkEntry.objects.create(
                    customer=customer,
                    date=form.cleaned_data['date'],
                    quantity_ml=form.cleaned_data['quantity_ml'],
                )
                return redirect('accounts:customer_list')
    else:
        form = MilkEntryForm()
    tab = request.GET.get('tab', 'manual') if request.method == 'GET' else 'manual'
    return _entry_page(request, tab, form=form)


@login_required(login_url='login')
@require_http_methods(["GET", "POST"])
def edit_entry(request, entry_id):
    entry = get_object_or_404(MilkEntry, id=entry_id)
    if request.method == 'POST':
        form = MilkEntryForm(request.POST, instance=entry)
        if form.is_valid():
            form.save()
            return redirect('accounts:customer_detail', customer_id=entry.customer.id)
    else:
        form = MilkEntryForm(instance=entry)
    return render(request, 'accounts/entry_form.html', {'form': form, 'title': 'Edit Milk Entry'})


@login_required(login_url='login')
@require_http_methods(["POST"])
def delete_entry(request, entry_id):
    entry       = get_object_or_404(MilkEntry, id=entry_id)
    customer_id = entry.customer.id
    entry.delete()
    return redirect('accounts:customer_detail', customer_id=customer_id)


# =========================================================
# CHART & PDF
# =========================================================

@login_required(login_url='login')
def chart_data(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)
    entries  = MilkEntry.objects.filter(customer=customer).order_by('date')[:30]
    labels   = [e.date.strftime('%Y-%m-%d') for e in entries]
    data     = [float(e.litres) for e in entries]
    return JsonResponse({'labels': labels, 'data': data})


@login_required(login_url='login')
def bill_pdf(request, customer_id, year=None, month=None):
    customer = get_object_or_404(Customer, id=customer_id)
    if year and month:
        entries  = MilkEntry.objects.filter(
            customer=customer, date__year=year, date__month=month
        ).order_by('date')
        filename = f"bill_{customer.name.replace(' ', '_')}_{year}_{month:02d}"
    else:
        entries  = MilkEntry.objects.filter(customer=customer).order_by('date')
        filename = f"bill_{customer.name.replace(' ', '_')}_all"

    total_ml     = entries.aggregate(total=Sum('quantity_ml'))['total'] or 0
    total_litres = round(Decimal(total_ml) / Decimal(1000), 2) if total_ml else Decimal(0)
    total_amount = round((Decimal(total_ml) / Decimal(1000)) * Decimal(PRICE_PER_LITRE), 2) if total_ml else Decimal(0)

    pdf_buffer = generate_bill_pdf(
        customer=customer,
        entries=entries,
        total_ml=total_ml,
        total_litres=total_litres,
        total_amount=total_amount,
        price_per_litre=PRICE_PER_LITRE,
        year=year,
        month=month,
    )

    response = HttpResponse(pdf_buffer.getvalue(), content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}.pdf"'
    return response


# =========================================================
# MONTHLY SUMMARY
# =========================================================

@login_required(login_url='login')
def monthly_summary(request):
    today = timezone.localdate()

    try:
        selected_month = int(request.GET.get('month', today.month))
        selected_year  = int(request.GET.get('year',  today.year))
        if not (1 <= selected_month <= 12):
            selected_month = today.month
        if selected_year < 2000 or selected_year > today.year + 1:
            selected_year = today.year
    except (ValueError, TypeError):
        selected_month = today.month
        selected_year  = today.year

    start_current = date(selected_year, selected_month, 1)
    last_day      = calendar.monthrange(selected_year, selected_month)[1]
    end_current   = date(selected_year, selected_month, last_day)

    if selected_month == 1:
        prev_year, prev_month = selected_year - 1, 12
    else:
        prev_year, prev_month = selected_year, selected_month - 1

    start_previous = date(prev_year, prev_month, 1)
    last_day_prev  = calendar.monthrange(prev_year, prev_month)[1]
    end_previous   = date(prev_year, prev_month, last_day_prev)

    def build_summary(start_date, end_date):
        entries      = MilkEntry.objects.filter(date__range=[start_date, end_date]).select_related('customer')
        summary      = {}
        total_ml_all = 0
        for entry in entries:
            cid = entry.customer.id
            if cid not in summary:
                summary[cid] = {'name': entry.customer.name, 'total_ml': 0, 'amount': Decimal(0)}
            summary[cid]['total_ml'] += entry.quantity_ml
            summary[cid]['amount']   += entry.amount
            total_ml_all             += entry.quantity_ml

        summary_list = []
        for data in summary.values():
            summary_list.append({
                'name':     data['name'],
                'total_ml': data['total_ml'],
                'litres':   round(Decimal(data['total_ml']) / Decimal(1000), 2),
                'amount':   round(data['amount'], 2),
            })

        return (
            summary_list,
            round(sum(item['amount'] for item in summary_list), 2),
            round(Decimal(total_ml_all) / Decimal(1000), 2),
        )

    current_summary,  current_total_amount,  current_total_litres  = build_summary(start_current,  end_current)
    previous_summary, previous_total_amount, previous_total_litres = build_summary(start_previous, end_previous)

    month_names = [
        'January', 'February', 'March',     'April',   'May',      'June',
        'July',    'August',   'September', 'October', 'November', 'December',
    ]
    months_list   = [{'value': i + 1, 'label': month_names[i]} for i in range(12)]
    earliest      = MilkEntry.objects.order_by('date').values_list('date', flat=True).first()
    earliest_year = earliest.year if earliest else today.year
    years_list    = list(range(today.year, earliest_year - 1, -1))

    return render(request, 'accounts/monthly_summary.html', {
        'selected_month':         selected_month,
        'selected_year':          selected_year,
        'months_list':            months_list,
        'years_list':             years_list,
        'current_tab_label':      f"{month_names[selected_month - 1]} {selected_year}",
        'previous_tab_label':     f"{month_names[prev_month - 1]} {prev_year}",
        'current_summary':        current_summary,
        'current_total_amount':   current_total_amount,
        'current_total_litres':   current_total_litres,
        'start_current':          start_current,
        'end_current':            end_current,
        'previous_summary':       previous_summary,
        'previous_total_amount':  previous_total_amount,
        'previous_total_litres':  previous_total_litres,
        'start_previous':         start_previous,
        'end_previous':           end_previous,
    })


# =========================================================
# PAYMENT VIEWS
# =========================================================

@login_required(login_url='login')
def add_payment(request, customer_id):
    customer = get_object_or_404(Customer, id=customer_id)

    today               = timezone.localdate()
    first_of_this_month = today.replace(day=1)
    last_month_end      = first_of_this_month - datetime.timedelta(days=1)
    last_month_start    = last_month_end.replace(day=1)

    # ── Compute last month's milk charges (for display only) ──────────────
    # These are NOT yet added to balance_amount in the DB.
    # balance_amount is a running ledger updated only when:
    #   (a) a payment is recorded  → balance -= paid_amount
    #   (b) month-end roll-over    → balance += month_charges  (separate process)
    # We show total_outstanding = balance + last_month so the customer can
    # see everything they owe, but we write only balance_amount back.
    total_qty_ml = (
        MilkEntry.objects
        .filter(customer=customer, date__gte=last_month_start, date__lte=last_month_end)
        .aggregate(total=Sum('quantity_ml'))['total'] or 0
    )
    prev_month_total  = round(Decimal(total_qty_ml) / Decimal(1000) * Decimal(str(PRICE_PER_LITRE)), 2)

    # total_outstanding is shown in the UI so the customer knows full dues.
    # It is NOT used to compute the new balance on save.
    total_outstanding = customer.balance_amount + prev_month_total

    # ── Summarise all previous payments for this customer ─────────────────
    all_payments = (
        Payment.objects
        .filter(customer=customer)
        .order_by('-paid_on', '-created_at')
    )
    total_already_paid = all_payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    if request.method == 'POST':
        form = PaymentForm(request.POST)
        if form.is_valid():
            paid_amount = form.cleaned_data['amount']
            if paid_amount <= 0:
                form.add_error('amount', 'Payment amount must be greater than zero.')
            else:
                payment          = form.save(commit=False)
                payment.customer = customer
                payment.save()

                # ── FIX: deduct from balance_amount ONLY ──────────────────
                # Previously: customer.balance_amount = total_outstanding - paid_amount
                # That double-counted prev_month_total (balance already carries
                # all prior unpaid charges; adding last month again inflated it).
                # Correct logic: payment reduces the stored running balance.
                customer.balance_amount = customer.balance_amount - paid_amount
                customer.save()

                messages.success(
                    request,
                    f'Payment of ₹{paid_amount:.2f} recorded for {customer.name}. '
                    f'Updated balance: ₹{customer.balance_amount:.2f}'
                )
                return redirect('accounts:customer_detail', customer_id=customer.id)
    else:
        form = PaymentForm()

    recent_payments = Payment.objects.filter(customer=customer).order_by('-paid_on')[:5]

    return render(request, 'accounts/payment_form.html', {
        'form':               form,
        'customer':           customer,
        'prev_month_total':   prev_month_total,
        'total_outstanding':  total_outstanding,
        'total_already_paid': round(total_already_paid, 2),
        'all_payments':       all_payments,
        'recent_payments':    recent_payments,
    })


@login_required(login_url='login')
def payment_history(request, customer_id=None):
    selected_customer = None
    if customer_id:
        selected_customer = get_object_or_404(Customer, id=customer_id)
        payments = Payment.objects.filter(customer=selected_customer)
    else:
        payments = Payment.objects.select_related('customer').all()

    filter_customer_id = request.GET.get('customer_id')
    if filter_customer_id and not customer_id:
        try:
            selected_customer = Customer.objects.get(id=filter_customer_id)
            payments          = payments.filter(customer=selected_customer)
        except Customer.DoesNotExist:
            pass

    filter_month = request.GET.get('month')
    if filter_month:
        try:
            year, month = filter_month.split('-')
            payments = payments.filter(paid_on__year=int(year), paid_on__month=int(month))
        except (ValueError, AttributeError):
            pass

    payments         = payments.order_by('-paid_on', '-created_at')
    total_paid       = payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    all_customers    = Customer.objects.order_by('name')
    customer_summary = (
        Payment.objects
        .values('customer__id', 'customer__name')
        .annotate(total=Sum('amount'))
        .order_by('-total')
    )

    return render(request, 'accounts/payment_history.html', {
        'payments':          payments,
        'total_paid':        round(total_paid, 2),
        'selected_customer': selected_customer,
        'all_customers':     all_customers,
        'customer_summary':  customer_summary,
        'filter_month':      filter_month or '',
        'payment_count':     payments.count(),
    })


@login_required(login_url='login')
def edit_payment(request, payment_id):
    payment  = get_object_or_404(Payment, id=payment_id)
    customer = payment.customer

    if request.method == 'POST':
        form = PaymentForm(request.POST, instance=payment)
        if form.is_valid():
            old_amount              = payment.amount
            new_amount              = form.cleaned_data['amount']
            form.save()
            # Adjust balance: undo old payment, apply new payment
            customer.balance_amount = customer.balance_amount + old_amount - new_amount
            customer.save()
            messages.success(request, f'Payment updated. New balance: ₹{customer.balance_amount:.2f}')
            return redirect('accounts:payment_history')
    else:
        form = PaymentForm(instance=payment)

    return render(request, 'accounts/edit_payment.html', {
        'form': form, 'payment': payment, 'customer': customer,
    })


@login_required(login_url='login')
@require_http_methods(["POST"])
def delete_payment(request, payment_id):
    payment  = get_object_or_404(Payment, id=payment_id)
    customer = payment.customer
    # Restore balance: deleting a payment means customer owes that amount again
    customer.balance_amount += payment.amount
    customer.save()
    payment.delete()
    messages.success(
        request,
        f'Payment of ₹{payment.amount:.2f} deleted. '
        f'Balance restored to ₹{customer.balance_amount:.2f}'
    )
    return redirect('accounts:payment_history')


# =========================================================
# MISC
# =========================================================

@login_required(login_url='login')
def calculator_view(request):
    return render(request, "accounts/calculator.html")


# =========================================================
# AI DOCUMENT PROCESSING — UPLOAD VIEWS
# =========================================================

@login_required(login_url='login')
def upload_entries(request):
    if request.method == "POST":
        source = request.POST.get("source", "file")

        # ── Branch 1: Camera capture (base64 data URI) ──────────────────────
        if source == "camera":
            image_data = request.POST.get("camera_image_data", "").strip()
            if not image_data:
                return _entry_page(request, "camera",
                                   error="No camera image received. Please capture a photo first.")

            # Strip the data URI prefix: "data:image/jpeg;base64,<data>"
            if "," in image_data:
                image_data = image_data.split(",", 1)[1]

            try:
                import base64
                image_bytes = base64.b64decode(image_data)
            except Exception:
                return _entry_page(request, "camera",
                                   error="Camera image data is corrupted. Please try again.")

            filename = f"camera_{timezone.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            path = default_storage.save(
                f"uploads/{filename}",
                ContentFile(image_bytes),
            )

        # ── Branch 2: Regular file upload ────────────────────────────────────
        else:
            uploaded_file = request.FILES.get("file")
            if not uploaded_file:
                return _entry_page(request, "upload",
                                   error="No file selected. Please choose a file or use the camera.")

            path = default_storage.save(
                f"uploads/{uploaded_file.name}",
                ContentFile(uploaded_file.read()),
            )

        # ── AI processing (common for both branches) ─────────────────────────
        try:
            extracted_data = process_file_with_ai(path)
        except Exception as e:
            tab = "camera" if source == "camera" else "upload"
            return _entry_page(request, tab, error=f"AI Processing Failed: {e}")

        request.session['ai_preview'] = extracted_data
        return redirect("accounts:preview_entries")

    return _entry_tab_redirect("upload")


@login_required(login_url='login')
def preview_entries(request):
    preview_data = request.session.get('ai_preview', [])
    customers    = Customer.objects.all()

    existing_entries      = list(MilkEntry.objects.values_list("customer__name", "date"))
    existing_entries      = [[name, str(d)] for name, d in existing_entries]
    existing_entries_json = json.dumps(existing_entries, ensure_ascii=False)

    return render(request, "accounts/preview_entries.html", {
        "entries":          preview_data,
        "customers":        customers,
        "existing_entries": existing_entries_json,
    })


@login_required(login_url='login')
@require_http_methods(["POST"])
def confirm_entries(request):
    total_rows      = int(request.POST.get("total_rows", 0))
    saved_entries   = []
    skipped_entries = []

    with transaction.atomic():
        for i in range(total_rows):
            try:
                if not request.POST.get(f"include_{i}"):
                    continue

                customer_name = request.POST.get(f"customer_{i}", "").strip()
                date_str      = request.POST.get(f"date_{i}")
                quantity_raw  = request.POST.get(f"quantity_{i}", "0")

                if not customer_name or not date_str:
                    skipped_entries.append({"row": i, "reason": "Missing data"})
                    continue

                parsed_date = parse_date(date_str)
                if not parsed_date:
                    skipped_entries.append({"row": i, "reason": "Invalid date"})
                    continue

                try:
                    quantity = int(quantity_raw)
                except ValueError:
                    skipped_entries.append({"row": i, "reason": "Invalid quantity"})
                    continue

                if quantity < 0 or quantity > 10000:
                    skipped_entries.append({"row": i, "reason": "Suspicious quantity"})
                    continue

                customer = (
                    Customer.objects.filter(name__iexact=customer_name).first()
                    or Customer.objects.create(name=customer_name)
                )

                if MilkEntry.objects.filter(customer=customer, date=parsed_date).exists():
                    skipped_entries.append({"row": i, "reason": "Duplicate entry"})
                    continue

                MilkEntry.objects.create(
                    customer=customer,
                    date=parsed_date,
                    quantity_ml=quantity,
                )
                saved_entries.append({
                    "customer":    customer.name,
                    "date":        str(parsed_date),
                    "quantity_ml": quantity,
                })

            except Exception as e:
                skipped_entries.append({"row": i, "reason": str(e)})
                continue

    logger.info("AI_AUDIT %s", json.dumps({
        "user":            request.user.username,
        "saved":           saved_entries,
        "skipped":         skipped_entries,
        "total_processed": total_rows,
    }, ensure_ascii=False))

    request.session.pop("ai_preview", None)
    return redirect("accounts:customer_list")


# =========================================================
# PASTED TEXT ENTRY
# =========================================================

def _check_register_text(text):
    """
    Return (has_date, unread_lines) so that no pasted line is dropped silently.
    A line is unread if it is neither a valid date nor a 'name quantity' row
    below a valid date.
    """
    has_date, current_ok, unread = False, False, []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.lower() in ("ml", "l"):
            continue
        if _DATE_RE.match(line):
            current_ok = bool(_parse_register_text(line + "\ncheck 1"))
            has_date = has_date or current_ok
            if not current_ok:
                unread.append(f"Line {number}: {line}")
        elif not (current_ok and _ROW_RE.match(line)):
            unread.append(f"Line {number}: {line}")
    return has_date, unread


@login_required(login_url='login')
@require_http_methods(["GET", "POST"])
def text_entry(request):
    if request.method != "POST":
        return _entry_tab_redirect("text")

    context = {"entry_text": ""}

    text = request.POST.get("entry_text", "").strip()
    context["entry_text"] = text
    has_date, unread = _check_register_text(text)

    if not text:
        context["error"] = "Please paste your milk entries."
    elif not has_date:
        context["error"] = "Add a date line first, for example 01-january-2027."
    elif unread and _parse_register_text(text):
        context["error"] = "Some lines could not be read. Fix them and try again."
        context["unread"] = unread
    else:
        try:
            request.session['ai_preview'] = process_text_with_ai(text)
            return redirect("accounts:preview_entries")
        except Exception as e:
            logger.exception("Text entry processing failed")
            context["error"] = f"AI Processing Failed: {e}"

    return _entry_page(request, "text", **context)


# =========================================================
# AI CORE — OCR.Space API
# =========================================================

def _call_ocrspace_api(file_bytes, filename, language="eng"):
    """
    Send raw bytes to the OCR.Space API and return extracted text.
    language codes: "eng" = English | "tam" = Tamil
    OCREngine 2 is better for handwriting.
    isTable=True preserves column/row structure.
    """
    api_key  = getattr(settings, "OCRSPACE_API_KEY", "helloworld")

    ext      = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
    mime_map = {
        "jpg":  "image/jpeg", "jpeg": "image/jpeg",
        "png":  "image/png",  "bmp":  "image/bmp",
        "tiff": "image/tiff", "tif":  "image/tiff",
        "gif":  "image/gif",  "webp": "image/webp",
        "pdf":  "application/pdf",
    }
    mime = mime_map.get(ext, "image/jpeg")

    payload = {
        "apikey":            api_key,
        "language":          language,
        "isOverlayRequired": "false",
        "detectOrientation": "true",
        "scale":             "true",
        "OCREngine":         "2",
        "isTable":           "true",
    }

    response = requests.post(
        "https://api.ocr.space/parse/image",
        data=payload,
        files={"file": (filename, file_bytes, mime)},
        timeout=60,
    )
    response.raise_for_status()

    result = response.json()
    if result.get("IsErroredOnProcessing"):
        error_msg = result.get("ErrorMessage", ["Unknown OCR.Space error"])
        raise Exception(f"OCR.Space error: {error_msg}")

    parsed_results = result.get("ParsedResults") or []
    text = "\n".join(r.get("ParsedText", "") for r in parsed_results).strip()

    print("\n========== OCR.Space TEXT ==========")
    print(text[:500])
    print("=====================================\n")
    return text


def _extract_from_image(file_path):
    """
    Extract text from an image using OCR.Space API.
    Two passes (English + Tamil) for mixed-script dairy registers.
    """
    filename = os.path.basename(file_path)

    with default_storage.open(file_path, "rb") as f:
        file_bytes = f.read()

    text_eng = _call_ocrspace_api(file_bytes, filename, language="eng")

    try:
        text_tam = _call_ocrspace_api(file_bytes, filename, language="tam")
    except Exception as exc:
        print(f"[OCR] Tamil pass failed (non-fatal): {exc}")
        text_tam = ""

    if len(text_tam) > len(text_eng):
        return (text_tam + "\n" + text_eng).strip()
    return (text_eng + "\n" + text_tam).strip()


def _extract_from_pdf(file_path):
    """
    Two-stage PDF extraction:
      Stage 1 — pdfplumber (fast, lossless for digital PDFs)
      Stage 2 — OCR.Space per page (fallback for scanned/image PDFs),
                pages rendered with pypdfium2 (pure pip, no poppler needed)

    FIX: previously the *longer* of layout-text / word-text was kept, and
    layout-text (layout=True) is always longer because it pads every line
    with spaces to the page width. That sent ~90,000 characters of mostly
    blank padding to the AI. Now the compact word-based text is preferred.
    """
    try:
        import pdfplumber
    except ImportError:
        raise Exception(
            "pdfplumber is required for PDF extraction. Run: pip install pdfplumber"
        )

    with default_storage.open(file_path, "rb") as f:
        pdf_bytes = f.read()

    def _reconstruct_lines_from_words(page):
        words = page.extract_words(keep_blank_chars=False, x_tolerance=5, y_tolerance=5)
        if not words:
            return ""
        rows = {}
        for w in words:
            y_key = round(w["top"] / 3) * 3
            rows.setdefault(y_key, []).append(w)
        lines = []
        for y_key in sorted(rows.keys()):
            row_words = sorted(rows[y_key], key=lambda w: w["x0"])
            lines.append("  ".join(w["text"] for w in row_words))
        return "\n".join(lines)

    pages_text = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            # Compact text first; plain extract_text() (no layout padding) as backup
            best = _reconstruct_lines_from_words(page) or (page.extract_text() or "")
            pages_text.append(best)
            print(f"[PDF] Page extracted ({len(best)} chars): {best[:120]!r}")

    text = "\n".join(pages_text).strip()
    if text:
        return text

    print("[PDF] No selectable text — falling back to OCR.Space per page")
    try:
        import pypdfium2 as pdfium
    except ImportError:
        raise Exception(
            "pypdfium2 is required for scanned PDF OCR. Run: pip install pypdfium2"
        )

    pdf_doc        = pdfium.PdfDocument(pdf_bytes)
    all_text_parts = []

    for page_num, pdf_page in enumerate(pdf_doc, start=1):
        pil_img = pdf_page.render(scale=200 / 72).to_pil().convert("RGB")
        buf = io.BytesIO()
        pil_img.save(buf, format="JPEG", quality=85)   # JPEG keeps size under OCR.Space limit
        img_bytes     = buf.getvalue()
        page_filename = f"page_{page_num}.jpg"

        text_eng = _call_ocrspace_api(img_bytes, page_filename, language="eng")
        try:
            text_tam = _call_ocrspace_api(img_bytes, page_filename, language="tam")
        except Exception as exc:
            print(f"[PDF OCR] Tamil pass page {page_num} failed (non-fatal): {exc}")
            text_tam = ""

        if len(text_tam) > len(text_eng):
            all_text_parts.append((text_tam + "\n" + text_eng).strip())
        else:
            all_text_parts.append((text_eng + "\n" + text_tam).strip())

    return "\n".join(all_text_parts)


def _extract_from_docx(file_path):
    """Extract text from .docx using python-docx."""
    try:
        from docx import Document
    except ImportError:
        raise Exception("python-docx is required. Run: pip install python-docx")

    with default_storage.open(file_path, "rb") as f:
        doc = Document(io.BytesIO(f.read()))

    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text.strip():
                    paragraphs.append(cell.text.strip())
    return "\n".join(paragraphs)


def _extract_from_doc(file_path):
    """Legacy .doc via antiword (apt install antiword on Linux)."""
    with default_storage.open(file_path, "rb") as f:
        doc_bytes = f.read()
    tmp = os.path.join(os.environ.get("TEMP", "/tmp"), "_uploaded.doc")
    with open(tmp, "wb") as tf:
        tf.write(doc_bytes)
    try:
        result = subprocess.run(["antiword", tmp], capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except FileNotFoundError:
        pass
    raise Exception(
        "Could not read .doc file. Install antiword: "
        "https://www.winfield.demon.nl/ (Windows) or apt install antiword (Linux)"
    )


def _extract_from_xlsx(file_path):
    """Extract text from .xlsx / .xls / .ods spreadsheets."""
    with default_storage.open(file_path, "rb") as f:
        raw = f.read()
    try:
        import openpyxl
        wb   = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        rows = []
        for sheet in wb.worksheets:
            for row in sheet.iter_rows(values_only=True):
                line = "\t".join(str(c) if c is not None else "" for c in row)
                if line.strip():
                    rows.append(line)
        return "\n".join(rows)
    except Exception:
        import pandas as pd
        df = pd.read_excel(io.BytesIO(raw))
        return df.to_string(index=False)


def _extract_from_csv(file_path):
    with default_storage.open(file_path, "rb") as f:
        return f.read().decode("utf-8", errors="ignore")


def _extract_from_txt(file_path):
    with default_storage.open(file_path, "rb") as f:
        return f.read().decode("utf-8", errors="ignore")


def _extract_from_rtf(file_path):
    with default_storage.open(file_path, "rb") as f:
        raw = f.read().decode("utf-8", errors="ignore")
    text = re.sub(r'\{[^{}]*\}', '', raw)
    text = re.sub(r'\\[a-z]+\d* ?', '', text)
    text = re.sub(r'[{}\\]', '', text)
    return text.strip()


def _extract_from_odt(file_path):
    try:
        from odf import teletype
        from odf.opendocument import load as odf_load
    except ImportError:
        raise Exception("odfpy is required for .odt extraction. Run: pip install odfpy")

    with default_storage.open(file_path, "rb") as f:
        doc = odf_load(io.BytesIO(f.read()))
    return teletype.extractText(doc.text)


# =========================================================
# DISPATCH TABLE
# =========================================================

IMAGE_EXTS = {"jpg", "jpeg", "png", "bmp", "tiff", "tif", "webp", "gif"}

EXTRACTOR_MAP = {
    **{ext: _extract_from_image for ext in IMAGE_EXTS},
    "pdf":  _extract_from_pdf,
    "docx": _extract_from_docx,
    "doc":  _extract_from_doc,
    "odt":  _extract_from_odt,
    "rtf":  _extract_from_rtf,
    "xlsx": _extract_from_xlsx,
    "xls":  _extract_from_xlsx,
    "ods":  _extract_from_xlsx,
    "csv":  _extract_from_csv,
    "tsv":  _extract_from_csv,
    "txt":  _extract_from_txt,
    "md":   _extract_from_txt,
    "log":  _extract_from_txt,
    "text": _extract_from_txt,
}


# =========================================================
# JSON EXTRACTION HELPER
# =========================================================

def _extract_json_array(text):
    """
    Extract the first complete JSON array using bracket counting.
    Handles nested structures and escaped quotes inside strings.
    Returns parsed list or None.
    """
    start = text.find('[')
    if start == -1:
        return None

    depth, in_string, escape_next = 0, False, False

    for i, ch in enumerate(text[start:], start):
        if escape_next:
            escape_next = False
            continue
        if ch == '\\' and in_string:
            escape_next = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == '[':
            depth += 1
        elif ch == ']':
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None


# =========================================================
# DETERMINISTIC REGISTER PARSER (runs BEFORE the AI)
# =========================================================
# Handles the usual register layout:
#
#     01-november-2026
#                Ml
#     sutha        1200
#     Infa school  2000
#
# A date line applies to all rows below it (even across PDF page breaks).
# Misspelled months ("nevember") are matched fuzzily. Fast, free and 100%
# repeatable — the AI is only used when this finds nothing.

_MONTHS = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
]
_DATE_RE = re.compile(r'^\s*(\d{1,2})[-/. ]([A-Za-z]+)[-/. ](\d{2,4})\s*$')
_ROW_RE  = re.compile(r'^\s*(.+?)\s+(\d+(?:\.\d+)?)\s*(ml|l|ltr|litres?)?\s*$', re.I)


def _month_number(word):
    w = word.lower()
    for i, m in enumerate(_MONTHS, 1):
        if len(w) >= 3 and m.startswith(w[:3]):
            return i
    close = difflib.get_close_matches(w, _MONTHS, n=1, cutoff=0.6)
    return _MONTHS.index(close[0]) + 1 if close else None


def _parse_register_text(text):
    rows, current = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower() in ("ml", "l"):
            continue

        m = _DATE_RE.match(line)
        if m:
            month = _month_number(m.group(2))
            year  = int(m.group(3))
            if year < 100:
                year += 2000
            try:
                current = date(year, month, int(m.group(1))) if month else None
            except ValueError:
                current = None
            continue

        m = _ROW_RE.match(line)
        if m and current:
            qty  = float(m.group(2))
            unit = (m.group(3) or "").lower()
            if unit.startswith("l") and unit != "ml":   # litres -> ml
                qty *= 1000
            rows.append({
                "customer":    re.sub(r"\s+", " ", m.group(1)).strip(),
                "date":        current.isoformat(),
                "quantity_ml": int(qty),
            })
    return rows


# =========================================================
# MAIN AI PROCESSING FUNCTION
# =========================================================

def process_file_with_ai(file_path):
    extension = file_path.rsplit(".", 1)[-1].lower()
    extractor = EXTRACTOR_MAP.get(extension)

    if extractor is None:
        try:
            with default_storage.open(file_path, "rb") as f:
                text_content = f.read().decode("utf-8", errors="ignore")
            if not text_content.strip():
                raise ValueError("empty")
        except Exception:
            raise Exception(
                f"Unsupported file type: .{extension}. "
                "Supported: " + ", ".join(sorted(EXTRACTOR_MAP.keys()))
            )
    else:
        text_content = extractor(file_path)

    if not text_content.strip():
        raise Exception("Could not extract readable text from the document.")

    return process_text_with_ai(text_content)


def process_text_with_ai(text_content):
    """Turn register text into preview rows (used by file upload and pasted text)."""
    # ── Step 1: deterministic parser (no AI needed for a clean register) ──
    parsed_rows = _parse_register_text(text_content)
    print(f"[PARSER] rows={len(parsed_rows)} days={len({r['date'] for r in parsed_rows})}")
    if parsed_rows:
        preview = []
        for r in parsed_rows:
            ok = 0 <= r["quantity_ml"] <= 50000
            preview.append({
                **r,
                "confidence": 0.95 if ok else 0.2,
                "valid":      ok,
            })
        return preview

    # ── Step 2: AI fallback for messy / unstructured documents ────────────
    groq_client = Groq(api_key=settings.GROQ_API_KEY)

    prompt = f"""
You are an intelligent dairy billing assistant. Extract milk supply entries from the text below.

Rules:
- Customer names may be in English OR Tamil script — preserve them exactly as written.
- IMPORTANT: Customer names in a dairy register are often NICKNAMES or UNUSUAL WORDS.
  A word like "laptop", "scooter", "mobile", "tower" etc. that appears on the LEFT side
  of a row followed by a number IS the customer nickname. Do NOT skip it, do NOT replace
  it with null, and do NOT rename it. Extract it exactly as written.
- The document structure is a list where each row is:
      <customer_name>   <quantity_in_ml>
  Every row with a name on the left AND a number on the right is one entry.
  Do NOT skip any row. Do NOT leave the customer field blank or null.
- Dates may appear in many formats. Normalise ALL dates to ISO format YYYY-MM-DD:
    * "February 2026" or "Feb 2026"  ->  "2026-02-01"
    * "01/02/2026" or "1-2-26"       ->  "2026-02-01"
    * "01 Feb 26"                    ->  "2026-02-01"
    * "14-may-2026"                  ->  "2026-05-14"
    * A bare day number like "5" inside a document already headed "March 2026" -> "2026-03-05"
- A date header applies to ALL rows below it until the next date header appears.
- Extract quantity in ml. If a litre value is given (e.g. "2.5 L"), convert to ml (2500).
- If only a bare number exists with no unit, assume ml.
- Column headers like "Ml" or "ML" are NOT customer names — skip them.
- If a 0 ml quantity is detected, accept it (zero supply that day is still a valid entry).

CRITICAL output format:
- Your ENTIRE response must be a single raw JSON array.
- No explanations, no markdown, no code fences, no backticks, no preamble.
- If no entries are found return exactly: []
- Do NOT wrap the array in an object. Start with [ and end with ].
- Each element: {{"customer": "<name>", "date": "YYYY-MM-DD", "quantity_ml": <integer>}}

Text:
{text_content}
"""

    response = groq_client.chat.completions.create(
        model=settings.GROQ_MODEL,
        messages=[
            {
                "role":    "system",
                "content": (
                    "You are a JSON-only data extractor. "
                    "You NEVER use markdown, code fences, or explanations. "
                    "You output ONLY raw JSON arrays, nothing else. "
                    "Customer names may contain Tamil or other non-ASCII characters — preserve them exactly."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0,
    )

    raw_output   = (response.choices[0].message.content or "").strip()
    print("[AI RAW OUTPUT]", raw_output[:500])

    clean_output = re.sub(r"```(?:json)?\s*", "", raw_output).strip()
    clean_output = re.sub(r"```\s*$", "", clean_output, flags=re.MULTILINE).strip()

    parsed = _extract_json_array(clean_output)

    if parsed is None:
        obj_match = re.search(r"\{.*?\}", clean_output, re.DOTALL)
        if obj_match:
            try:
                parsed = [json.loads(obj_match.group(0))]
            except json.JSONDecodeError:
                parsed = None

    if parsed is None:
        raise Exception(
            f"AI did not return valid JSON. "
            f"Raw response (first 300 chars): {raw_output[:300]!r}"
        )

    if parsed == []:
        raise Exception(
            "No entries were found in this file. Check that each day has a date "
            "line (e.g. 01-november-2026) followed by 'name  quantity' rows."
        )

    preview_list = []
    for row in parsed:
        try:
            quantity = int(row.get("quantity_ml", 0))
        except Exception:
            quantity = 0

        confidence = 0.2 if (quantity < 0 or quantity > 50000) else 0.9
        preview_list.append({
            "customer":    row.get("customer"),
            "date":        row.get("date"),
            "quantity_ml": quantity,
            "confidence":  confidence,
            "valid":       confidence > 0.5,
        })

    return preview_list
