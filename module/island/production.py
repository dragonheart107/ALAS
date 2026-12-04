from dataclasses import replace
from datetime import datetime

from module.base.button import ButtonGrid
from module.base.decorator import cached_on_screenshot, del_cached_property, has_cached_property
from module.base.timer import Timer
from module.base.utils import area_offset, area_pad, color_mask
from module.exception import RequestHumanTakeover
from module.island.assets import *
from module.island.data import DIC_ISLAND_PRODUCTION_PLACE, DIC_ISLAND_SLOT
from module.island.utils import (
    get_configured_season, get_slot_ingredient_source_slots, item_name_with_id, production_place_name_with_id,
)
from module.island_handler.dock import IslandDock, dock_character_matches
from module.island_handler.exchange import FISH_MEAT_SOURCES
from module.island_handler.production_worker_config import (
    WORKER_WORKERJUU,
    get_effective_worker_pool,
    get_min_stamina,
    get_unavailable_characters,
)
from module.island_handler.recipe import IslandProductionRestart, IslandRecipe
from module.logger import logger
from module.map_detection.utils import Points
from module.ui.page import page_island, page_island_manage


ANCHOR_AREA = (452, 7, 481, 36)
DETECT_AREA = (192, 69, 1221, 653)
PRODUCTION_TOP_Y = 70
NAME_AREA = (0, 0, 265, 39)
TAB_SIZE = (490, 159)
TAB_DELTA = (539, 183.5)
SLOT_ORIGIN = (62, 59)
SLOT_SIZE = (86, 86)
SLOT_DELTA = (95 - 1/3, 0)
TICK_AREA = (30, 35, 52, 51)
TICK_SEARCH_AREA = area_pad(TICK_AREA, pad=-2)
CHARACTER_SELECT_TITLE_AREA = (515, 144, 765, 202)
# Highest emotion a character can have
EMOTION_MAX = 150

# Built-in pools, used for a place without a configured worker pool.
# Dedicated place skills, then shared skills. Names within each pool are unordered;
# the production dock sorts candidates by their current working efficiency.
# Unrestricted skills, such as Laffey's, use the general fallback.
PRODUCTION_WORKERS = {
    101: (('Saratoga', 'Chen_Hai'), ('Explorer', 'Hwah_Jah')),  # Farm
    102: (('Shimakaze', 'Nagato', 'Atago'), ()),  # Ranch
    201: (('Agir',), ()),  # Fishery
    401: (('Unicorn', 'Fei_Yuen'), ('Oceana',)),  # Mine
    402: (('New_Jersey', 'Mogador'), ('Oceana',)),  # Woods
    501: (('Taihou', 'Amagi_chan'), ('Explorer', 'Hwah_Jah')),  # Orchard
    502: (('Hood', 'Yat_Sen'), ('Explorer', 'Hwah_Jah')),  # Nursery
    601: (('Ying_Swei',), ('Chang_Feng',)),  # Golden Koi
    602: ((), ('Chang_Feng',)),  # Polar Bear
    603: ((), ('Chang_Feng',)),  # Manjuu Eatery
    604: ((), ('Chang_Feng',)),  # Grill
    703: (('Takao', 'Argus'), ()),  # Lumber
    704: (('William_D_Porter',), ()),  # Machinery
    706: (('Tashkent', 'Anchorage'), ()),  # Crafts
    901: (('Friedrich_der_Grosse', 'Belfast'), ('Chang_Feng',)),  # Cafe
}
# Natural Business A at level 50 without attribute training, excluding restaurant
# specialists covered by named waitress settings. Reserve these at stamina cap 150.
BUSINESS_WORKERS = {
    'Hood', 'Unicorn', 'Shimakaze', 'Javelin',
    'Yat_Sen', 'Fei_Yuen', 'Taihou', 'Argus',
}


def production_slot_name_with_id(slot_id):
    place_id = DIC_ISLAND_SLOT[slot_id]['place']
    return f'{production_place_name_with_id(place_id)} slot {slot_id}'


class IslandProduction(IslandRecipe, IslandDock):
    slot_finish_time = {}
    _first_run = True
    # Current place's roster in efficiency order; None until a complete scan.
    production_dock = None
    _production_loaded = False

    # main menu related methods
    def _get_tabs(self):
        area = (DETECT_AREA[0] + ANCHOR_AREA[0], DETECT_AREA[1] + ANCHOR_AREA[1], DETECT_AREA[2] - TAB_SIZE[0] + ANCHOR_AREA[2], DETECT_AREA[3] - TAB_SIZE[1] + ANCHOR_AREA[3])
        image = self.image_crop(area, copy=True)
        anchors = TEMPLATE_ISLAND_PRODUCTION_ANCHOR_ICON.match_multi(image, similarity=0.92, threshold=5)
        logger.attr('Production_tabs', len(anchors))
        rows = Points([(0., a.area[1]) for a in anchors]).group(threshold=5)
        return rows

    @cached_on_screenshot
    def production_grid(self):
        return self.get_production_grid()

    def get_production_grid(self):
        rows = self._get_tabs()
        count = len(rows)
        if count in (2, 3):
            origin_y = min(rows[:, 1]) + DETECT_AREA[1]
        else:
            logger.warning(f'Found {count} production rows, assume tabs are at top')
            origin_y = PRODUCTION_TOP_Y

        production_grid = ButtonGrid(
            origin=(192, origin_y), delta=TAB_DELTA, button_shape=TAB_SIZE,
            grid_shape=(2, count), name='PRODUCTION_GRID'
        )
        return production_grid

    @cached_on_screenshot
    def production_names(self):
        return self.get_production_codename()

    def get_production_codename(self):
        template_to_codename = {
            TEMPLATE_ISLAND_PRODUCTION_FIELD: 101,
            TEMPLATE_ISLAND_PRODUCTION_RANCH: 102,
            TEMPLATE_ISLAND_PRODUCTION_FISHERY: 201,
            TEMPLATE_ISLAND_PRODUCTION_MINE: 401,
            TEMPLATE_ISLAND_PRODUCTION_WOOD: 402,
            TEMPLATE_ISLAND_PRODUCTION_ORCHARD: 501,
            TEMPLATE_ISLAND_PRODUCTION_NURSERY: 502,
            TEMPLATE_ISLAND_PRODUCTION_KOI: 601,
            TEMPLATE_ISLAND_PRODUCTION_BEAR: 602,
            TEMPLATE_ISLAND_PRODUCTION_EATERY: 603,
            TEMPLATE_ISLAND_PRODUCTION_GRILL: 604,
            TEMPLATE_ISLAND_PRODUCTION_LUMBER: 703,
            TEMPLATE_ISLAND_PRODUCTION_MACHINERY: 704,
            TEMPLATE_ISLAND_PRODUCTION_ELECTRONIC: 705,
            TEMPLATE_ISLAND_PRODUCTION_CRAFTS: 706,
            TEMPLATE_ISLAND_PRODUCTION_CAFE: 901,
        }
        name_grid = self.production_grid.crop(NAME_AREA, name='PRODUCTION_NAME_GRID')
        name_images = [self.image_crop(button.area, copy=True) for button in name_grid.buttons]
        codenames = []
        for image in name_images:
            for template, codename in template_to_codename.items():
                if template.match(image):
                    codenames.append(codename)
                    break
            else:
                logger.warning('Failed to recognize production name')
                codenames.append(None)
        places = [
            production_place_name_with_id(place_id)
            if place_id in DIC_ISLAND_PRODUCTION_PLACE else f'Unknown ({place_id})'
            for place_id in codenames
        ]
        logger.attr('Codenames', codenames)
        logger.attr('Production_places', places)
        return codenames

    @cached_on_screenshot
    def slot_grids(self):
        return self.get_production_slot_grids()

    def get_production_slot_grids(self):
        slot_grids = {}
        names = self.production_names
        for codename, button in zip(names, self.production_grid.buttons):
            if codename not in DIC_ISLAND_PRODUCTION_PLACE:
                logger.warning(f'Codename {codename} not found in DIC_ISLAND_PRODUCTION_PLACE, skip slot grid creation')
                continue
            slot_length = len(DIC_ISLAND_PRODUCTION_PLACE[codename]['slot'])
            slot_grid = ButtonGrid(
                origin=(button.area[0] + SLOT_ORIGIN[0], button.area[1] + SLOT_ORIGIN[1]), delta=SLOT_DELTA, button_shape=SLOT_SIZE,
                grid_shape=(slot_length, 1), name=f'{codename}_SLOT_GRID'
            )
            slot_grids[codename] = slot_grid
        return slot_grids

    def is_slot_finished(self, slot_button: Button):
        area = area_offset(TICK_SEARCH_AREA, slot_button.area[:2])
        image = self.image_crop(area, copy=False)
        white = color_mask(image, (255, 255, 255), threshold=15)
        return TEMPLATE_ISLAND_PRODUCTION_SLOT_TICK.match(white, similarity=0.70)

    def is_slot_empty(self, slot_button: Button):
        image = self.image_crop(slot_button.area, copy=True)
        return TEMPLATE_ISLAND_PRODUCTION_SLOT_EMPTY.match(image)

    def _production_popup_shown(self):
        return self.is_enter_window_shown() or self.appear(ISLAND_PRODUCTION_RERUN, offset=(20, 20))

    def _dismiss_production_popup(self):
        retry_click = self.get_interval_timer(ISLAND_CLICK_SAFE_AREA, interval=2)
        if not (self._production_popup_shown() or self.is_island_get_items() or self.is_island_level_up()):
            retry_click.clear()
            return False
        if retry_click.reached_and_reset():
            self.device.click(ISLAND_CLICK_SAFE_AREA)
        return True

    def handle_production_loading(self, skip_first=True, after_drag=False):
        stable = Timer(0.3, count=1)
        retry_tab = Timer(2)
        previous_names = previous_y = None
        recovering = not self._production_loaded
        for _ in self.loop(timeout=12, skip_first=skip_first):
            if self._dismiss_production_popup():
                previous_names = None
                recovering = True
                continue
            names = self.production_names
            if len(names) < 4 or not any(names):
                if retry_tab.reached() and self.ui_page_appear(page_island_manage, offset=(0, 20)):
                    navbar = self._island_manage_side_navbar
                    if navbar.get_active(main=self) in (1, 2):
                        self.device.click(navbar.grids.buttons[0])
                        retry_tab.reset()
                previous_names = None
                recovering = True
                continue
            y = self.production_grid.origin[1]
            # The farm can pause below its top position before the list springs back.
            if 101 in names and y > PRODUCTION_TOP_Y + 2:
                previous_names = None
                recovering = True
                continue
            if None in names:
                recovering = True
            if not after_drag and not recovering:
                return True
            if names == previous_names:
                if not recovering and 101 not in names and 901 not in names and abs(y - previous_y) <= 2:
                    return True
                if y == previous_y:
                    if stable.reached():
                        self._production_loaded = True
                        return True
                    continue
            previous_names, previous_y = names, y
            stable.reset()
        self._production_loaded = False
        return False

    def _ensure_production_loaded(self, after_drag=False):
        if self.handle_production_loading(skip_first=not after_drag, after_drag=after_drag):
            return
        logger.warning('Production list is still unreadable, reschedule IslandProduction')
        self.config.task_delay(success=False)
        self.config.task_stop()

    def next_page(self):
        return self._swipe_production_page(reverse=False)

    def prev_page(self):
        return self._swipe_production_page(reverse=True)

    def _swipe_production_page(self, reverse):
        self._ensure_production_loaded()
        if (101 if reverse else 901) in self.production_names:
            logger.info('Already at production list boundary')
            return False
        previous = {place_id: button.area[1]
                    for place_id, button in zip(self.production_names, self.production_grid.buttons)
                    if place_id is not None}
        complete = len(previous) == len(self.production_grid.buttons)
        name = 'PRODUCTION_PREV_PAGE_SWIPE' if reverse else 'PRODUCTION_NEXT_PAGE_SWIPE'
        self.island_list_drag(self.production_grid, DETECT_AREA, (690, 70, 720, 650),
                              490 if reverse else -490, name, adb_distance=465)
        self._ensure_production_loaded(after_drag=True)
        current = {place_id: button.area[1]
                   for place_id, button in zip(self.production_names, self.production_grid.buttons)
                   if place_id is not None}
        shared = previous.keys() & current.keys()
        direction = 1 if reverse else -1
        moved = any((current[place_id] - previous[place_id]) * direction > 2 for place_id in shared)
        if not shared and complete and len(current) == len(self.production_grid.buttons):
            # Building IDs follow the production list order, including pages with no shared row.
            moved = max(current) < min(previous) if reverse else min(current) > max(previous)
        if moved:
            self.device.click_record_remove(name)
        return True

    def ensure_top_page(self):
        for _ in self.loop():
            if not self.prev_page():
                break
        self.device.click_record_clear()

    def is_enter_window_shown(self):
        return self.image_color_count(CHARACTER_SELECT_TITLE_AREA, (62, 193, 255), threshold=30, count=6000)

    def _get_production_slot_button(self, slot_id):
        place_id = DIC_ISLAND_SLOT[slot_id]['place']
        grid = self.slot_grids.get(place_id)
        if grid is None:
            return None
        index = DIC_ISLAND_PRODUCTION_PLACE[place_id]['slot'].index(slot_id)
        return grid.buttons[index]

    def claim_slot_reward(self, slot_button: Button, slot_id):
        if not self.is_slot_finished(slot_button):
            logger.warning(f'Slot {slot_button} is not finished, cannot receive reward')
            return False
        for _ in self.loop(timeout=4):
            if self.handle_island_additional():
                continue
            if self.appear_then_click(ISLAND_PRODUCTION_RECEIVE, offset=(120, 20), interval=2):
                continue
            if self.ui_page_appear(page_island_manage, interval=2) and not self.is_enter_window_shown():
                current = self._get_production_slot_button(slot_id)
                if current is not None:
                    self.device.click(current)
                continue
            if self.is_enter_window_shown() and self.appear(ISLAND_PRODUCTION_SELECT_CHARACTER, offset=(60, 20)):
                break
        for _ in self.loop():
            if self.handle_island_additional():
                continue
            if self._production_popup_shown():
                self.device.click(ISLAND_CLICK_SAFE_AREA)
                continue
            if self.match_template_color(page_island_manage.check_button) and not self.is_enter_window_shown() and not self.appear(ISLAND_PRODUCTION_SELECT_CHARACTER, offset=(60, 20)):
                return True

    def claim_reward_in_page(self):
        for place_id in self.slot_grids:
            for slot_id in DIC_ISLAND_PRODUCTION_PLACE[place_id]['slot']:
                slot_button = self._get_production_slot_button(slot_id)
                if slot_button is None:
                    continue
                if self.is_slot_finished(slot_button) or self.slot_finish_time.get(slot_id, datetime.max) <= datetime.now():
                    if self.claim_slot_reward(slot_button, slot_id):
                        self.claimed_slots.add(slot_id)
                    if slot_id in self.slot_finish_time:
                        del self.slot_finish_time[slot_id]
                if place_id == 201 and self.is_slot_empty(slot_button):
                    self.has_empty_fishery_slot = True

    def claim_all_rewards(self):
        logger.hr("Claim Production Rewards", level=2)
        self.claimed_slots = set()
        self.has_empty_fishery_slot = False
        self.ensure_top_page()
        while 1:
            self.claim_reward_in_page()
            if not self.next_page():
                break

    # worker selection

    def select_production_character(self, place_id, slot_id):
        """
        Select a character for a slot, scanning the dock once per place.

        Fork: a configured worker pool (the place's or slot's own, plus pools borrowed
        from idle places) replaces the built-in PRODUCTION_WORKERS pools. Its priority is
        the order of the list, its eligibility is free with at least MinStaminaToAssign
        stamina, and it has no general fallback: None means Workerjuu.
        Without a configured pool the upstream rules apply.
        Waitresses of restaurants that have not run today and ReservedCharacters are
        never used, in both modes.

        Returns:
            Character: Selected, None if no character is available.
        """
        pool = get_effective_worker_pool(self.config, place_id, slot_id=slot_id)
        unavailable = get_unavailable_characters(self.config)
        if pool:
            logger.info(f'Use configured worker pool of {production_slot_name_with_id(slot_id)}')
            ordered = True
            tiers = [list(pool)]
            blacklist = set(unavailable)
            emotion = (get_min_stamina(self.config), EMOTION_MAX)
            emotion_limit = None
        else:
            ordered = False
            tiers = [group for group in PRODUCTION_WORKERS.get(place_id, ()) if group]
            # Keep dedicated and shared workers within the places covered by their skills.
            blacklist = {
                name for groups in PRODUCTION_WORKERS.values() for group in groups for name in group
            }
            blacklist.difference_update(name for group in tiers for name in group)
            blacklist.update(unavailable)
            tiers.append(None)  # General fallback accepts any eligible character.
            emotion = (100, EMOTION_MAX)
            emotion_limit = (100, EMOTION_MAX)

        def available(character):
            if not dock_character_matches(
                    character, identity='any', emotion=emotion, emotion_limit=emotion_limit,
                    blacklist=blacklist):
                return False
            if ordered:
                return True
            return character.identity not in BUSINESS_WORKERS or character.emotion_limit < EMOTION_MAX

        def pick(characters):
            """The character to use from characters in dock order, None if no one is available."""
            characters = list(characters)
            for candidates in tiers:
                if candidates is None:
                    found = next((c for c in characters if available(c)), None)
                elif ordered:
                    by_name = {c.identity: c for c in characters}
                    found = next((by_name[name] for name in candidates
                                  if name in by_name and available(by_name[name])), None)
                else:
                    found = next((c for c in characters if c.identity in candidates and available(c)), None)
                if found:
                    return found
            return None

        reverse = self.production_dock is None
        if reverse:
            dock = {}
            preferred = tiers[0]

            def record_page(characters):
                for character in characters:
                    if character.identity in (None, '', 'unknown', 'Workerjuu'):
                        continue
                    # Preserve first-seen efficiency order, but never retain a button.
                    dock[character.identity] = replace(character, button=None)
                if ordered:
                    # The best character seen so far wins only if every name before it was seen too
                    best = pick(dock.values())
                    if best is None or any(name not in dock for name in preferred[:preferred.index(best.identity)]):
                        return None
                    return next((c for c in characters if c.identity == best.identity), None)
                # The first eligible worker in the highest pool cannot be outranked later.
                for character in characters:
                    if (preferred is None or character.identity in preferred) and available(character):
                        return character
                return None

            logger.info(f'Scan production dock for {production_place_name_with_id(place_id)}')
            character, completed = self.island_dock_search(record_page, descending=True, disabled=('grade',))
            if character:
                logger.attr('Production worker', character.identity)
                # An early exit leaves the place roster incomplete; select this live button.
                return character if self.island_dock_select_one(character.button) else None
            if not completed:
                logger.warning('Production dock scan incomplete, discard roster')
                return None
            self.production_dock = dock
        else:
            dock = self.production_dock
            logger.info(f'Reuse production dock for {production_place_name_with_id(place_id)}')

        target = pick(dock.values())
        if target is None:
            if not reverse:
                # A new slot opens at the top; use the usual Workerjuu sort there.
                self.island_dock_sort_method_dsc_set(enable=False)
            return None
        logger.attr('Production worker', target.identity)

        def match_page(characters):
            for character in characters:
                if character.identity == target.identity:
                    return character if available(character) else False
            return None

        # The discovery pass ends at the bottom; later slots start at the top.
        character, _ = self.island_dock_search(
            match_page, descending=not reverse, reverse=reverse, disabled=('grade',))
        if character and self.island_dock_select_one(character.button):
            return character
        self.production_dock = None
        return None

    def _clear_recipe_cache(self):
        del_cached_property(self, 'recipe_id_sequence')
        del_cached_property(self, 'all_recipe_stocks')

    def dispatch_slot(self, slot_id, force_workerjuu=False):
        """
        Args:
            slot_id (int):
            slot_button (Button):
            force_workerjuu (bool): Use Workerjuu whatever the worker pools say, set by the retry.

        Returns:
            bool: False if production did not start. None if it started.
        """
        place_id = DIC_ISLAND_SLOT[slot_id]['place']
        if place_id == 102 and slot_id != self.working_slot_id:
            self._clear_recipe_cache()
        for _ in self.loop():
            if self.is_in_island_dock():
                break
            if self.appear_then_click(ISLAND_PRODUCTION_SELECT_CHARACTER, offset=(60, 20), interval=1):
                continue
            if self.match_template_color(page_island_manage.check_button, interval=1) and not self.is_enter_window_shown():
                current = self._get_production_slot_button(slot_id)
                if current is not None:
                    self.device.click(current)
                continue
        if force_workerjuu or self.config.IslandProduction_UseWorkerjuuByDefault:
            worker = self.island_dock_select_workerjuu()
        else:
            worker = self.select_production_character(place_id, slot_id)
            if not worker:
                logger.warning(
                    f'No available character for {production_slot_name_with_id(slot_id)}, '
                    'use Workerjuu for this slot'
                )
                worker = self.island_dock_select_workerjuu(descending=None)
        if not worker:
            logger.warning(f'Failed to select a worker for {production_slot_name_with_id(slot_id)}')
            self.island_dock_quit()
            return False
        is_workerjuu = worker.identity == WORKER_WORKERJUU
        emotion = float('inf') if is_workerjuu else worker.emotion
        logger.attr('Worker emotion', emotion)
        self.island_dock_select_confirm(self.is_in_recipe_menu)
        target_time = super().run(slot_id=slot_id, emotion=emotion)
        if target_time is not None:
            dock = self.production_dock
            if dock and worker.identity in dock:
                dock[worker.identity] = replace(dock[worker.identity], status='occupied')
            target_time = target_time.replace(microsecond=0)
            self.slot_finish_time[slot_id] = target_time
            self.ensure_island_production_page()
        else:
            logger.warning(f'Failed to start production for {production_slot_name_with_id(slot_id)}')
            # Recipes left after a failed run mean none of them fits the worker emotion,
            # since a recipe that can't be started is dropped from the sequence.
            # Checked before the ranch caches below are deleted, which would rescan the recipe page.
            emotion_limited = not is_workerjuu and bool(self.recipe_id_sequence)
            if slot_id in [9031, 9032, 9033, 9034]:
                self._clear_recipe_cache()
            self.ui_back(check_button=page_island_manage.check_button)
            self.ensure_island_production_page()
            if emotion_limited:
                # Too tired for the rest of this place as well, skip the character in the roster
                dock = self.production_dock
                if dock and worker.identity in dock:
                    dock[worker.identity] = replace(dock[worker.identity], emotion=0)
                logger.info(f'Worker {worker.identity} (emotion {emotion}) is too tired for the remaining recipes, '
                            'retry with Workerjuu')
                return self.dispatch_slot(slot_id, force_workerjuu=True)
            return False

    def dispatch_place(self, place_id, slots_to_check=None):
        if place_id not in self.slot_grids:
            place = (
                production_place_name_with_id(place_id)
                if place_id in DIC_ISLAND_PRODUCTION_PLACE else f'Unknown production place ({place_id})'
            )
            logger.error(f'{place} not found in current production page')
            return False
        place = production_place_name_with_id(place_id)
        if slots_to_check is not None and not slots_to_check.intersection(
                DIC_ISLAND_PRODUCTION_PLACE[place_id]['slot']):
            logger.info(f'Skip {place}: no new ingredients from completed production')
            return
        logger.info(f'Dispatch production place: {place}')
        self.production_dock = None
        is_first = True
        for slot_id in DIC_ISLAND_PRODUCTION_PLACE[place_id]['slot']:
            if slots_to_check is not None and slot_id not in slots_to_check:
                continue
            # Ranch slots each have a different recipe.
            if (not is_first and place_id != 102
                    and has_cached_property(super(), 'recipe_id_sequence') and not self.recipe_id_sequence):
                logger.info(f'No more recipe for {place}, skip remaining slots')
                break
            is_first = False
            slot_button = self._get_production_slot_button(slot_id)
            if slot_button is None or not self.is_slot_empty(slot_button):
                continue
            while 1:
                try:
                    self.dispatch_slot(slot_id)
                    break
                except IslandProductionRestart as e:
                    item = item_name_with_id(e.item_id)
                    if e.success:
                        logger.info(f'Acquired ingredient {item}, retry {place} slot {slot_id}')
                    else:
                        self.failed_buy_items = getattr(self, 'failed_buy_items', set()) | {e.item_id}
                        logger.warning(f'Failed to acquire {item}, retry {place} slot {slot_id} with available stock')
                    self.production_dock = None
                    self.ensure_island_production_page()
        self._clear_recipe_cache()

    def dispatch_all(self, check_all_empty_slots=False):
        logger.hr("Dispatch Production", level=2)
        slots_to_check = None
        if not check_all_empty_slots:
            # Empty sources mean no upstream production to wait for.
            season = get_configured_season(self.config)
            slots_to_check = self.claimed_slots.copy()
            for slot_id in DIC_ISLAND_SLOT:
                sources = get_slot_ingredient_source_slots(slot_id, season)
                if not sources or self.claimed_slots.intersection(sources):
                    slots_to_check.add(slot_id)
            if not slots_to_check:
                logger.info('No completed production or external rewards to retry empty slots')
                return
        self.ensure_top_page()
        self.failed_buy_items = set()
        dispatched_places = set()
        while 1:
            for place_id in self.slot_grids:
                if place_id not in dispatched_places:
                    self.dispatch_place(place_id, slots_to_check=slots_to_check)
                    dispatched_places.add(place_id)
            if not self.next_page():
                break

    def ensure_island_production_page(self):
        for _ in self.loop(timeout=6):
            if self._production_popup_shown() or self.ui_page_appear(page_island_manage, offset=(0, 20)):
                break
            if self._dismiss_production_popup():
                continue
            self.ui_ensure(page_island_manage)
            self._production_loaded = False
            break
        self._ensure_production_loaded()

    def exchange_surplus_fish(self):
        """
        Exchange fish above their hard floor, reserve and task target into fish meat,
        which holds more PT, and record the fish meat stock for fish production.
        """
        logger.hr("Exchange Surplus Fish", level=2)
        self.ui_goto_island_shop()
        keep = self.get_fish_keep_items()
        for meat_id in FISH_MEAT_SOURCES:
            result = self.island_exchange_fish_meat(meat_id, keep=keep)
            if result is not None:
                self.fish_meat_stock[meat_id] = result.after
        self.ui_back(check_button=page_island.check_button)
        self.ensure_island_production_page()

    def run(self):
        self.ensure_island_production_page()
        slot_finish_time = self.config.cross_get("IslandProduction.Storage.Storage.SlotFinishTime", default={})
        self.slot_finish_time = {int(k): datetime.fromisoformat(v) for k, v in slot_finish_time.items()}
        self.fish_meat_stock = {}
        check_all_empty_slots = self.config.cross_get(
            "IslandProduction.Storage.Storage.CheckAllEmptySlots", default=False)
        # Keep a full check pending until this run's claims and dispatch finish.
        if not check_all_empty_slots:
            self.config.cross_set("IslandProduction.Storage.Storage.CheckAllEmptySlots", True)
        check_all_empty_slots = check_all_empty_slots or IslandProduction._first_run
        self.claim_all_rewards()
        yaml_text = self.config.cross_get("IslandProduction.IslandProduction.DailyBufferItems", "")
        if not yaml_text or yaml_text == "{}":
            logger.critical('No daily buffer items found in config, please run Island Production Planner first')
            raise RequestHumanTakeover('No daily buffer items found in config, please run Island Production Planner first')
        if (self.claimed_slots.intersection(DIC_ISLAND_PRODUCTION_PLACE[201]['slot'])
                or self.has_empty_fishery_slot):
            self.exchange_surplus_fish()
        self.dispatch_all(check_all_empty_slots=check_all_empty_slots)
        next_run_time = list(self.slot_finish_time.values())
        with self.config.multi_set():
            sorted_items = sorted(self.slot_finish_time.items(), key=lambda kv: (kv[1], kv[0]))
            slot_finish_time = {k: v.isoformat(sep=' ') for k, v in sorted_items}
            self.config.cross_set("IslandProduction.Storage.Storage.SlotFinishTime", slot_finish_time)
            self.config.cross_set("IslandProduction.Storage.Storage.CheckAllEmptySlots", False)
            if next_run_time:
                self.config.task_delay(target=next_run_time)
            else:
                self.config.task_delay(minute=30)
        IslandProduction._first_run = False
