# Rapprocher le RNB d'autres données

Ces trois algorithmes relient les bâtiments du RNB à ce que décrivent d'autres bases : un fichier de gymnases, la carte de l'IGN ou le cadastre.

## Retrouver le bâtiment d'une base externe

Une autre base décrit un lieu par un point, une adresse ou un nom. On cherche à quels bâtiments du RNB il correspond, avec le point, puis l'adresse, puis le nom, et on s'arrête dès qu'une étape trouve.

![Recherche en trois étapes, par le point, par l'adresse puis par le nom. Si rien n'est trouvé, le lieu reste sans identifiant RNB.](base-externe.svg)

Dans le code : [guess_bdg_new.py](../../../app/batid/services/guess_bdg_new.py)

## Relier les bâtiments du RNB à ceux de la BD Topo

L'IGN (Institut national de l'information géographique et forestière) compare les bâtiments du RNB à ceux de la BD Topo, sa base de cartes, étape par étape. Un bâtiment qu'aucune étape n'a relié ne reçoit pas de nouveau lien. La dernière étape, qui relie les balcons, tourne encore, mais son retrait est prévu.

![Étapes successives qui comparent les bâtiments du RNB et de la BD Topo : bâtiments isolés, même identifiant, presque le même dessin, bâtiments qui se touchent, bâtiment à l'intérieur d'un autre, balcons.](appariement-bd-topo.svg)

Dans le code : [init-functions.sql, dans le dépôt rnb-bdtopo-sync](https://github.com/fab-geocommuns/rnb-bdtopo-sync/blob/main/db/init/init-functions.sql)

## Savoir sur quelles parcelles se trouve un bâtiment

On pose le dessin du bâtiment sur celui des parcelles du cadastre et on calcule la part du bâtiment dans chacune. Ce calcul compare des dessins : il ne dit rien de la propriété ni des impôts.

![Un bâtiment posé sur deux parcelles : 80 % de sa surface sur la parcelle A, 20 % sur la parcelle B. Un décalage entre le cadastre et le RNB peut donner une parcelle à tort.](batiment-parcelle.svg)

Dans le code : [bdg_on_plot.py](../../../app/batid/services/bdg_on_plot.py) et [list_bdg.py](../../../app/batid/list_bdg.py)
