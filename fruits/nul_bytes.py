"""Odrzucanie bajtu NUL w adresie. PostgreSQL go nie przyjmuje, więc zapytanie kończyłoby się błędem 500.

Pola formularzy sprawdza samo Django (ProhibitNullCharactersValidator) – tu zostaje ścieżka i parametry GET.
"""
from django.http import HttpResponseBadRequest


class RejectNulBytesMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if "\x00" in request.path or any("\x00" in v for values in request.GET.lists() for v in (values[0], *values[1])):
            return HttpResponseBadRequest("Nieprawidłowe żądanie.", content_type="text/plain; charset=utf-8")
        return self.get_response(request)
