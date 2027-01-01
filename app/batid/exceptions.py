from django.conf import settings


class BANUnknownCleInterop(Exception):
    """this "clé d'interopérabilité" is not found in the BAN"""


class BANUnknownBanId(Exception):
    """this BAN ID is not found in the BAN, is inactive or has no "clé
    d'interopérabilité" """


class CantBuildAddressFromBANId(Exception):
    """No local address holds this BAN ID and we do not build one from the BAN ID
    alone"""


class BANAPIDown(Exception):
    """looks like the BAN API is down"""


class BANInvalidBanId(Exception):
    """BAN API returns a banId which is not a UUID"""


class BANBadRequest(Exception):
    """BAN API returns a 400 error code"""


class BANBadResultType(Exception):
    """BAN result has not the expected type (ie 'voie' instead of 'numero')"""


class BANCleInteropConflict(Exception):
    """The BAN gives an interop key to an address, while a local address holding
    this key (whatever its case) has another BAN ID"""


class BANBanIdMismatch(Exception):
    """The BAN gives an interop key another BAN ID than the one we were given
    for it (eg by a BAL row)"""


class BalAddressConflict(Exception):
    """The address of a BAL row matches no single local address: its key is held
    by several local addresses which can not be told apart"""


class BanFileDuplicateBanIdError(Exception):
    """The BAN file of a department holds the same reliable BAN ID on several rows"""


class BanFileTruncatedError(Exception):
    """The BAN file of a department holds far fewer addresses than our database:
    it is likely truncated"""


class ContributionFixTooBroad(Exception):
    """The criteria given to select contributions are not specific enough"""


class PlotUnknown(Exception):
    """The given plot id is not in the RNB database"""


class ForbiddenDjangoNativeFunction(Exception):
    """
    Django's native write functions (save(), delete(), queryset write operations)
    are forbidden on the Building model: they bypass the RNB business functions
    (create_new(), update(), deactivate(), ...) and would compromise the correct
    filling of the database. This is a programming error, not an API-facing one.
    """


class InvalidOperation(Exception):
    """The operation is not valid"""

    def api_message_with_details(self):
        details = str(self).strip()
        api_message = self.api_message()
        if details:
            api_message = f"{api_message}. {details}"
        return api_message

    def api_message(self):
        raise NotImplementedError("Subclasses must implement this method")


class OperationOnInactiveBuilding(InvalidOperation):
    """Some (many) operations are not permitted on inactive buildings"""

    def api_message(self):
        return "Cette opération est impossible sur un ID-RNB inactif"


class DatabaseInconsistency(Exception):
    """The database consistency is broken."""

    def api_message(self):
        return "La base est dans un état incohérent"


class RevertNotAllowed(InvalidOperation):
    """The revert operation is not allowed"""

    def api_message(self):
        return "Le retour en arrière de l'opération n'est pas possible, car les bâtiments concernés ont été modifiés depuis"


class EventAlreadyReverted(InvalidOperation):
    """The event has already been reverted, reverting it again would be a no-op"""

    def api_message(self):
        return "Cette édition a déjà fait l'objet d'un rollback"


class EventIsARevert(InvalidOperation):
    """A revert event is itself the result of a rollback and cannot be reverted"""

    def api_message(self):
        return "Cette édition est elle-même un rollback, elle ne peut pas être annulée"


class NotEnoughBuildings(InvalidOperation):
    """Not enough buildings were provided for the operation to succeed"""

    def api_message(self):
        return "Cette opération nécessite au moins deux ID-RNBs"


class InvalidWGS84Geometry(InvalidOperation):
    """The geometry is not a valid WGS 84 geometry"""

    def api_message(self):
        return "La géométrie n'est pas valide"


class BuildingTooLarge(InvalidOperation):
    """The geometry is too large for a building"""

    def api_message(self):
        return f"La surface du bâtiment est trop grande, le maximum autorisé est de {settings.MAX_BUILDING_AREA}m²"


class BuildingTooSmall(InvalidOperation):
    """The geometry is too small for a building"""

    def api_message(self):
        return f"La surface du bâtiment est trop petite, le minimum autorisé est de {settings.MIN_BUILDING_AREA}m²"


class BuildingCannotMove(InvalidOperation):
    """A building is not expected to move"""

    def api_message(self):
        return "La géometrie d'un bâtiment ne peut pas être déplacée sur une trop grande distance"


class ImpossibleShapeMerge(InvalidOperation):
    """The given shapes could not be merged"""

    def api_message(self):
        return "Pour fusionner des bâtiments, leurs géométries doivent être des polygones contigus. Veuillez d'abord mettre à jour les géométries des bâtiments"


class EventUnknown(Exception):
    """The given event_id is not in the RNB database"""


class INSEESireneAPIDown(Exception):
    """The INSEE SIRENE API returned an unexpected error"""


class INSEESireneAPIForbiddenUnit(Exception):
    """The INSEE SIRENE API denied access to this unit (403)"""


class INSEESireneAPITooManyRequests(Exception):
    """The INSEE SIRENE API rate limit was exceeded (429)"""


class INSEESireneAPIUnknownCode(Exception):
    """The INSEE SIRENE API returned an unhandled status code"""


class BuildingOverlapError(InvalidOperation):
    """A building overlaps too much with existing buildings"""

    def __init__(self, overlapping_buildings: list[dict]):
        """
        Args:
            overlapping_buildings: List of dicts with keys:
                - rnb_id: str
                - overlap_ratio: float (max ratio from both directions)
        """
        self.overlapping_buildings = overlapping_buildings
        super().__init__()

    def api_message(self):
        return (
            "Le bâtiment chevauche trop fortement un ou plusieurs bâtiments existants"
        )

    def api_message_with_details(self):
        details = ", ".join(
            [
                f"{b['rnb_id']} ({b['overlap_ratio']:.0%})"
                for b in self.overlapping_buildings
            ]
        )
        return f"{self.api_message()}. Bâtiments en conflit : {details}"
