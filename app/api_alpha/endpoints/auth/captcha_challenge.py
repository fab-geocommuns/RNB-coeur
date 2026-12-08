from api_alpha.utils.captcha import create_captcha_challenge
from django.conf import settings
from rest_framework.exceptions import NotFound
from rest_framework.response import Response
from rest_framework.views import APIView


# Internal to the site's account creation form: kept out of the public doc.
class CaptchaChallengeView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request, *args, **kwargs):
        if not settings.ENABLE_CAPTCHA:
            raise NotFound()
        return Response(
            create_captcha_challenge(), headers={"Cache-Control": "no-store"}
        )
