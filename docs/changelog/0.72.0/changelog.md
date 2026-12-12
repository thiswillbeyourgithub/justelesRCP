# 0.72.0 - 2026-12-12

## New features

- The search inside an RCP has keyboard shortcuts: f or Ctrl+K jumps to the search field from anywhere on the page, and the arrow keys walk through the results, each one scrolling to its passage. [93ba0f5]
  fr: La recherche dans un RCP a des raccourcis clavier : f ou Ctrl+K place le curseur dans le champ de recherche depuis n'importe où dans la page, et les flèches parcourent les résultats, chacun faisant défiler jusqu'à son passage. [93ba0f5]
- When something fails in the page (a script that does not load, an unexpected error), a red banner now says so at the top of the page instead of leaving a silently broken page. [0f17850]
  fr: Quand quelque chose échoue dans la page (un script qui ne se charge pas, une erreur inattendue), un bandeau rouge le signale désormais en haut de la page au lieu de laisser une page cassée sans explication. [0f17850]
- A tab left open or restored after an update reloads itself onto the new version, so the site you see is always the current one. [25e549e]
  fr: Un onglet resté ouvert ou restauré après une mise à jour se recharge sur la nouvelle version, si bien que le site affiché est toujours le plus récent. [25e549e]
- Adding ?debug=1 to an address opens a debugging console in the page, which helps report a problem from a phone. [a017b99]
  fr: Ajouter ?debug=1 à une adresse ouvre une console de débogage dans la page, pratique pour signaler un problème depuis un téléphone. [a017b99]

## Improvements

- AI assistants are pointed to the Markdown version of each page and to llms.txt, and are asked to credit the site and its author and to report failures. [a3ad20a, 05bb12f, 9bbc015, e78fe30, 7b5f775]
  fr: Les assistants IA sont orientés vers la version Markdown de chaque page et vers llms.txt, et invités à citer le site et son auteur et à signaler les échecs. [a3ad20a, 05bb12f, 9bbc015, e78fe30, 7b5f775]
- The About page has a link to report a bug on GitHub, credits the font, and links to the guided tour. [74fa33a]
  fr: La page « À propos » propose un lien pour signaler un bug sur GitHub, crédite la police de caractères et renvoie vers la visite guidée. [74fa33a]
- The services run on an updated Python image. [b7028d2, eb1aec5]
  fr: Les services tournent sur une image Python mise à jour. [b7028d2, eb1aec5]

## Bug fixes

- In the search inside an RCP, the rank badge of a result in the first row of a table is no longer cut off. [ce7ac7a]
  fr: Dans la recherche au sein d'un RCP, le numéro de rang d'un résultat situé dans la première ligne d'un tableau n'est plus tronqué. [ce7ac7a]
