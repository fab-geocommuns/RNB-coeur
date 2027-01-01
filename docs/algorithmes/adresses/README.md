# Les algorithmes d'adresses

Comment le RNB sait quelles adresses porte chaque bâtiment, et comment il les garde à jour.

## D'où viennent les premiers liens bâtiment-adresse

Au démarrage, le RNB a repris les liens entre bâtiments et adresses d'une autre base, la BDNB (Base de données nationale des bâtiments). Cette reprise n'a pas été refaite depuis.

![Un bâtiment de la BDNB est créé dans le RNB avec ses adresses s'il n'y est pas encore ; s'il y est déjà, ses adresses manquantes sont ajoutées ; si on ne peut pas trancher, rien n'est repris.](origine-liens-bdnb.svg)

Dans le code : [import_bdnb_2023_01.py](../../../app/batid/services/imports/import_bdnb_2023_01.py)

## Relier une adresse de la commune à un bâtiment

La commune place ses adresses sur une carte, dans sa Base Adresse Locale (BAL). Le RNB cherche le bâtiment qui porte chacune d'elles. Cet import est lancé à la main aujourd'hui, sa planification est suspendue.

![L'adresse est ajoutée au bâtiment sur lequel tombe son point, ou à défaut au seul bâtiment de la seule parcelle à 5 m ou moins ; dans le doute, aucun lien n'est créé.](lien-depuis-bal.svg)

Dans le code : [import_bal.py](../../../app/batid/services/imports/import_bal.py)

## Mettre à jour les adresses depuis la Base Adresse Nationale

La Base Adresse Nationale (BAN) publie un fichier d'adresses par département. Le RNB y prend les adresses nouvelles et les changements. Cet import est lancé à la main aujourd'hui, sa planification est suspendue.

![Chaque adresse du fichier est cherchée dans le RNB par son BAN ID, puis par sa clé : même BAN ID, elle est mise à jour ; même clé au même endroit, elle reçoit le BAN ID ; introuvable, elle est créée ; si les BAN ID de la commune ne sont pas fiables, une adresse déjà connue ne change pas.](import-ban.svg)

Dans le code : [import_ban.py](../../../app/batid/services/imports/import_ban.py)

## Remettre à jour les adresses périmées

Certaines adresses du RNB ont changé ou disparu dans la BAN depuis leur enregistrement. Cette remise à jour est lancée à la main.

![Une adresse encore présente dans la BAN est mise à jour si elle est au même endroit, sinon laissée telle quelle ; une adresse disparue est remplacée sur son bâtiment si la BAN en propose une assez proche et assez ressemblante, sinon elle reste telle quelle ; si aucun bâtiment ne l'a jamais portée, elle est supprimée.](mise-a-jour-adresses.svg)

Si un "bis" ou un "ter" n'est que d'un seul côté (12 et 12 bis, par exemple), l'adresse proposée n'est acceptée qu'à moins de 10 m et avec plus de 85 % de ressemblance.

Dans le code : [update_addresses_ban.py](../../../app/batid/services/imports/update_addresses_ban.py)
