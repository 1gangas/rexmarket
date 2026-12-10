from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect


class BannedUserMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, 'user', None)

        if user and user.is_authenticated and not user.is_active:
            logout(request)

            accept_header = request.headers.get('Accept', '')
            es_peticion_json = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest'
                or 'application/json' in accept_header
                or request.content_type == 'application/json'
                or request.path.startswith('/api/')
                or '/messages/' in request.path
                or '/tracking/' in request.path
                or request.path.startswith('/toggle-favorito/')
            )

            if es_peticion_json:
                return JsonResponse({
                    'banned': True,
                    'error': 'Tu cuenta se encuentra suspendida por infringir las normas de RexMarket.'
                }, status=403)

            messages.error(
                request,
                "Tu cuenta ha sido suspendida por infringir las normas de la comunidad. "
                "Puedes enviar una solicitud de apelación desde esta pantalla."
            )
            return redirect('login')

        return self.get_response(request)