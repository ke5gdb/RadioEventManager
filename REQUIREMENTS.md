# RadioEventManager #

RadioEventManager is a utility to assist amateur radio operators with the logistics and general operations of public service events, with an emphasis on bike rides, marathons, and triathlons. 

This tool shall be self-hosted on nothing more than a Raspberry Pi for local operations, but have the option to be published on a VPS or similar for the SAG request portal (described further below).



User views:
* Kanban-like board to handle action itmes (SAG requests, supply requests, pending traffic)
    * SAG reqeusts should include bib number, nature of request, time of request, source (phone call, request portal, etc) and location
    * Kanban board should move requests between these states: Requested, Assigned (SAG en route), In Route (SAG has picked up participant), Complete
* Mapping interface (OSM preferred) to display the location of all current resources
    * Data to be ingested from APRS primarily, but this should be modular so other tools can be used to ingest position data of resources
    * Ability to assign multiple APRS SSIDs to a given resource (aka W1XYZ-3 and W1XYZ-4 are two trackers in SAG 3, assign them both to SAG 3 and latest position packet wins)
    * GPX-import of course maps
    * Ability to manually add markers for rest stops or issues (right click menu)
    * Search box for location (address, intersection, whatever) -- needs further discussion depending on what APIs exist
    * Ability to create action item card from map (right click menu)

A public portal for SAG requests should be created. This portal is optional, but will immediately create a card on the action items board. The requester will be presented with these fields:
* Bib number
* Nature of request:
    * I need a ride
        * Mechanical issue
        * I'm tapping out
        * Medical issue (cramps, dehydration, road rash)
        * Other? 
    * I need mechanical assistance
        * Air
        * Tube
        * Tools
        * Other?
* Location (geo-located from browser position), confirmed with local map display
* Submit