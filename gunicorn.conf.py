"""Konfiguracja gunicorna – wczytywana automatycznie z katalogu roboczego (/app w obrazie).

Ukrywa nazwę i wersję serwera: domyślnie każda odpowiedź ma nagłówek „Server: gunicorn”, który podpowiada
atakującemu, pod jakie podatności szukać. gunicorn nie ma na to opcji, więc podmieniamy stałą przed startem workerów.
"""
import gunicorn.http.wsgi

gunicorn.http.wsgi.SERVER = "Owocownik"
