from api_alpha.endpoints.auth.mfa import AUTH_TAGS
from api_alpha.utils.authentication import IsSiteSession
from api_alpha.utils.rnb_doc import rnb_doc
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView


class SessionLogoutView(APIView):
    permission_classes = [IsSiteSession]

    @rnb_doc(
        {
            "post": {
                "summary": "Déconnexion",
                "description": "Ferme la session envoyée dans l'en-tête `Authorization: Token <identifiant de session>`. Les autres sessions du compte et ses clés d'API restent valables.",
                "operationId": "logout",
                "tags": AUTH_TAGS,
                "responses": {
                    "204": {"description": "Session fermée."},
                    "403": {
                        "description": "L'en-tête porte une clé d'API : seule une session peut être fermée."
                    },
                },
            }
        },
        with_400=False,
    )
    def post(self, request):
        request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SessionCheckView(APIView):
    """Lets the site check that its session is still open, which also pushes back
    its expiry: a visit without any authenticated call keeps the session alive."""

    permission_classes = [IsSiteSession]

    def get(self, request):
        return Response(status=status.HTTP_204_NO_CONTENT)
