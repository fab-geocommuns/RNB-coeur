# Signalements automatiques

Le RNB (Référentiel national des bâtiments) crée lui-même certains signalements : des messages posés sur la carte, qui demandent à une personne de vérifier un bâtiment.

## Bâtiment neuf indiqué par un opérateur internet

En janvier 2026, l'équipe RNB a lancé l'opération à la main, une seule fois, dans 7 départements (la Loire-Atlantique et les 6 de Provence-Alpes-Côte d'Azur), à partir d'un fichier qu'elle a préparé avec des données des opérateurs internet et de l'Arcep, le régulateur des télécoms : un signalement a été créé quand le RNB n'avait ni bâtiment ni signalement du même type à 10 m ou moins du point indiqué. Ensuite, chaque nuit, une vérification automatique ferme ceux de ces signalements qui sont encore ouverts et qui ont maintenant un bâtiment à 10 m ou moins.

![Schéma en 3 étapes : on regarde à 10 m autour du point de l'opérateur, on crée un signalement s'il n'y a ni bâtiment ni signalement du même type, puis chaque nuit on ferme ceux qui ont maintenant un bâtiment à 10 m ou moins](batiment-neuf-arcep.svg)

Dans le code : [arcep.py](../../../app/batid/services/reports/arcep.py)

## Bâtiment sans adresse

En janvier 2026, l'équipe RNB a lancé à la main, une seule fois, la création de signalements sur des bâtiments sans adresse : au plus 3 par case d'un quadrillage et 100 par département. Dans chaque département, un signalement tiré au sort cache une fève, gagnée par la première personne connectée à son compte qui y répond.

![Schéma en 3 étapes : on découpe le département en cases, on garde les bâtiments qui remplissent 4 conditions, puis on en prend au plus 3 par case et 100 par département](batiment-sans-adresse.svg)

Dans le code : [missing_addresses.py](../../../app/batid/services/reports/missing_addresses.py)
