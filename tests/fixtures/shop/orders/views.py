from celery import chain
from django.db import transaction
from django.utils import timezone

from . import tasks
from .models import Order
from .tasks import charge, export_orders, send_receipt, send_welcome


def checkout(request, order_id):
    order = Order.objects.get(pk=order_id)
    transaction.on_commit(lambda: send_receipt.delay(order.pk))
    charge.delay(order.pk, order.total)
    send_welcome.apply_async(args=(request.user.pk,), kwargs={"name": "Sam"}, countdown=30)
    export_orders.delay(42)
    tasks.create_invoice.delay(order)
    send_receipt(order.pk)
    tasks.send_receipt.apply_async((order.pk,), queue="emails", eta=timezone.now())


def pipeline(url):
    chain(tasks.fetch.s(url), tasks.parse.s()).delay()
    result = tasks.fetch.delay(url)
    return result.get(timeout=10)


def remind(user):
    tasks.send_welcome.delay(request_user_id(user), timezone.now())


def request_user_id(user):
    return user.pk
