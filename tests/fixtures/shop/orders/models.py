from django.db import models


class Order(models.Model):
    total = models.DecimalField(max_digits=10, decimal_places=2)
    created = models.DateTimeField(auto_now_add=True)


class Invoice(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
