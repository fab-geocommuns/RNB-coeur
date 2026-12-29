# Algorithmes de bâtiments

Comment un bâtiment entre dans le RNB, comment il est corrigé, et comment une erreur est annulée.

## Import des bâtiments de l'IGN

Quatre fois par an, le RNB télécharge la carte de l'IGN (la BD Topo), puis l'équipe compare ses bâtiments à ceux du RNB. Un bâtiment est créé, complété ou refusé selon la surface qu'il partage avec ses voisins.

![Un bâtiment de l'IGN est créé si tous les bâtiments voisins du RNB sont différents, complété si un seul est le même, et refusé si plusieurs sont le même ou si un seul cas est ambigu.](import-bd-topo.svg)

Dans le code : [candidate.py](../../../app/batid/services/candidate.py) et [import_bdtopo.py](../../../app/batid/services/imports/import_bdtopo.py)

## Contrôles quand on crée ou modifie un bâtiment

Un contour est refusé s'il est invalide, trop petit, trop grand, trop loin de l'ancien, ou s'il recouvre trop un bâtiment existant. Personne ne peut passer outre.

![Un contour est accepté s'il est valide, fait de 5 à 500 000 m², reste à moins de 20 m de l'ancien et n'a pas plus de 80 % de recouvrement avec un bâtiment existant. Sinon, rien n'est enregistré.](controles-edition.svg)

Dans le code : [building.py](../../../app/batid/models/building.py), [geo.py](../../../app/batid/utils/geo.py) et [building_overlap.py](../../../app/batid/services/building_overlap.py)

## Fusionner ou diviser des bâtiments

Une fusion réunit des bâtiments qui se touchent, une division sépare un bâtiment en plusieurs. Les anciens identifiants sont désactivés, jamais effacés, et mènent aux nouveaux.

![Après une fusion ou une division, les anciens identifiants sont désactivés et de nouveaux sont créés. Si une seule condition manque, tout est refusé et rien ne change.](fusion-scission.svg)

Dans le code : [building.py](../../../app/batid/models/building.py) et [geo.py](../../../app/batid/utils/geo.py)

## Annuler une modification

Quelques membres autorisés de l'équipe du RNB peuvent remettre un bâtiment dans son état d'avant. L'annulation s'ajoute à l'historique, rien n'est effacé.

![Annuler une création, une modification, une désactivation, une fusion ou une division remet le bâtiment comme avant. C'est refusé tant qu'une modification plus récente n'est pas annulée.](annulation.svg)

Dans le code : [rollback.py](../../../app/batid/services/rollback.py) et [building.py](../../../app/batid/models/building.py)

## Nettoyages déjà faits dans le RNB

Deux nettoyages ont été lancés à la main, une seule fois chacun : les constructions légères le 8 octobre 2024, les bâtiments de moins de 5 m² le 6 novembre 2025.

![Une petite construction légère collée à un autre bâtiment et un bâtiment de 4 m² sont désactivés. Un bâtiment isolé, un bâtiment de 5 m² et un point sans contour sont gardés.](nettoyages.svg)

Dans le code : [remove_light_buildings.py](../../../app/batid/services/data_fix/remove_light_buildings.py) et [deactivate_small_buildings.py](../../../app/batid/services/data_fix/deactivate_small_buildings.py)
