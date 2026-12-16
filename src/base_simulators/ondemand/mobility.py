# SPDX-FileCopyrightText: 2022 TOYOTA MOTOR CORPORATION and MaaS Blender Contributors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import dataclasses
import functools
import itertools
import logging
import time
import typing
from datetime import datetime, timedelta

import simpy
from core import Mobility, Network, Stop, Trip, User
from event import EventQueue
from ortools.constraint_solver import pywrapcp, routing_enums_pb2

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class Schedule:
    current: StopTime | None = None
    stop_times: typing.Sequence[StopTime] = dataclasses.field(default_factory=list)
    opens_at: datetime | None = None

    def __bool__(self):
        return bool(self.stop_times)

    def update(self, stop_times: typing.Sequence[StopTime]):
        self.stop_times = stop_times

        if not self.current or self.current.stop == self.stop_times[0].stop:
            self.pop()
        else:
            self.current.on = []
            self.current.off = []

        return self

    def pop(self):
        if self:
            self.current = self.stop_times[0]
            self.stop_times = self.stop_times[1:]
        else:
            self.current = None
            self.stop_times: list[StopTime] = []
        return self.current


@dataclasses.dataclass
class TimeoutWatchDog:
    limit_seconds: float  # [sec]
    start_time: float = dataclasses.field(default_factory=time.perf_counter)

    def limit_exceeded(self):
        elapsed = time.perf_counter() - self.start_time
        return elapsed > self.limit_seconds


@dataclasses.dataclass
class OnOff:
    on: User | None = None
    off: User | None = None


class Car(Mobility):
    """On-Demand Bus

    mobility that transport multiple users from a stop to another stop and operate to meet their requests.
    """

    def __init__(
        self,
        network: Network,
        queue: EventQueue,
        mobility_id: str,
        capacity: int,
        trip: Trip,
        stop: Stop,
        board_time: timedelta,
        max_delay_time: timedelta,
    ):
        super().__init__(mobility_id=mobility_id, trip=trip)
        self.network = network
        self.events = queue
        self.capacity = capacity
        self.schedule = Schedule()
        self._initial_stop = stop
        self._stop: Stop | None = stop
        self._moving: StopTime | None = None
        self._board_time: timedelta = board_time
        self._max_delay_time: timedelta = max_delay_time
        self._reserved_users: dict[str, User] = {}
        self._waiting_users: dict[str, User] = {}
        self._passengers: dict[str, User] = {}
        self._wait_until_scheduled: simpy.Process | None = None
        self._depot_return: simpy.Process | None = None

    def __str__(self):
        reserved = [e.user_id for e in self._reserved_users.values()]
        waiting = [e.user_id for e in self._waiting_users.values()]
        passenger = [e.user_id for e in self._passengers.values()]
        return (
            f"Car[{self.mobility_id}] with users({reserved=}, {waiting=}, {passenger=})"
        )

    def __repr__(self):
        fields = [
            f"network={self.network}",
            f"queue={self.events}",
            f"capacity={self.capacity}",
            f"trip={self._trip}",
            f"stop={self.stop}",
            f"board_time={self._board_time}",
            f"max_delay_time={self._max_delay_time}",
            f"schedule={self.schedule}",
            f"_reserved_users={self._reserved_users}",
            f"_waiting_users={self._waiting_users}",
            f"_passengers={self._passengers}",
        ]
        return "Car(" + ", ".join(fields) + ")"

    @property
    def env(self):
        return self.events.env

    @property
    def users(self):
        return (self._reserved_users | self._waiting_users | self._passengers).values()

    @property
    def reserved_users(self):
        return (self._reserved_users | self._waiting_users).values()

    @property
    def waiting_users(self):
        return self._waiting_users.values()

    @property
    def passengers(self):
        return self._passengers.values()

    @property
    def stop(self):
        return self._stop

    @property
    def board_time(self):
        return self._board_time

    @property
    def moving(self):
        return self._moving

    @property
    def waiting_until_scheduled(self):
        return bool(self._wait_until_scheduled and self._wait_until_scheduled.is_alive)

    def find_reserved_user(self, user_id: str):
        return self._reserved_users.get(user_id, None)

    def user_ready(self, user: User):
        self._reserved_users.pop(user.user_id)
        self._waiting_users.update({user.user_id: user})

    def arrived(self):
        # Let passengers whose destination is this stop get off.
        if users := [user for user in self.passengers if user.dst == self.stop]:
            yield self.env.timeout(self.board_time.total_seconds() / 60)
            for user in users:
                self._passengers.pop(user.user_id)
                self.events.arrived(mobility=self, user=user)

        if self.schedule.opens_at is not None:
            return

        if self.schedule:
            # After a depot return there is no current passenger stop to finish.
            current = self.schedule.current
            self._start_schedule(self.stop if current else self.schedule.pop().stop)
        else:
            self.schedule.pop()
            assert not len(self.passengers), self.passengers
            assert not self.waiting_users, self.waiting_users
            start_window, _ = self.window()
            if self.stop != self._initial_stop and (
                start_window is None or self.env.datetime_now < start_window
            ):
                # Fail-safe: return to the depot if service ended while the car was busy.
                logger.warning(
                    "Car %s became idle outside service hours; returning to the depot.",
                    self.mobility_id,
                )
                self.env.process(self._move_to_initial_stop())

    def _start_schedule(self, next_stop: Stop):
        _, end_window = self.window()
        if end_window is not None and self._depot_return is None:
            self._depot_return = self.env.process(
                self._move_to_initial_stop(end_window)
            )
        self.env.process(
            self.move(next_stop) if self.stop != next_stop else self.departed()
        )

    def _start_schedule_at_opening(self, opening: datetime):
        yield self.env.timeout_until(opening)
        assert self.stop is not None, f"{self} is still moving at service opening"
        assert self.schedule.current is None, (
            f"{self} is still serving its previous schedule"
        )
        self.schedule.opens_at = None
        self._start_schedule(self.schedule.pop().stop)

    def wait_until_scheduled(self):
        # wait until the scheduled arrival time
        if users := self.schedule.current.on:
            latest_arrival_time = max(user.desired_dept for user in users)
            if self.env.datetime_now < latest_arrival_time:
                try:
                    yield self.env.timeout_until(latest_arrival_time)
                except simpy.Interrupt:
                    return "interrupted"

    def departed(self):
        self._wait_until_scheduled = self.env.process(self.wait_until_scheduled())
        cause = yield self._wait_until_scheduled
        if cause == "interrupted":
            return

        while users := [
            user for user in self.schedule.current.on if user in self.waiting_users
        ]:
            assert self.schedule.current.stop == self.stop, (
                f"illegal current schedule of mobility={self.mobility_id}"
                f" with users={[e.user_id for e in users]} at {self.env.now=}:"
                f" {self.schedule.current.stop=} != {self.stop=}"
                f"\n  car={self!r}"
            )
            for user in users:
                assert user.org == self.stop
                self.events.departed(mobility=self, user=user)
                self._waiting_users.pop(user.user_id)
                self._passengers.update({user.user_id: user})
            yield self.env.timeout(self.board_time.total_seconds() / 60)

            assert len(self.passengers) <= self.capacity, (
                f"capacity over of mobility={self.mobility_id} on stop={self.stop}"
                f" with users={[e.user_id for e in users]} at {self.env.now=}:"
                f" len({[e.user_id for e in self.passengers]=}) > {self.capacity=}"
                f"\n  car={self!r}"
            )

        self.env.process(self.move(self.schedule.pop().stop))

    def _move_to_initial_stop(self, end: datetime | None = None):
        if end is not None:
            yield self.env.timeout_until(end)
            self._depot_return = None
        if self.moving or self.passengers or self.schedule.current is not None:
            # When service windows are consecutive, the car may already be serving
            # the next one while this closing timer is still pending.
            if end is not None:
                start_window, end_window = self.window()
                if start_window is not None and start_window <= self.env.datetime_now:
                    self._depot_return = self.env.process(
                        self._move_to_initial_stop(end_window)
                    )
            return
        if self._stop == self._initial_stop:
            return

        self.env.process(self.move(self._initial_stop))

    def move(self, to: Stop):
        assert self.stop

        duration = self.network.duration(self.stop.stop_id, to.stop_id)

        self.events.departed(mobility=self)
        self._moving = StopTime(
            stop=to, arrival=self.env.datetime_from(self.env.now + duration)
        )
        self._stop = None
        yield self.env.timeout(duration)
        self._stop = to
        self._moving = None
        self.events.arrived(mobility=self)

        self.env.process(self.arrived())

    def solve_new_route(self, new_user: User) -> Route | None:
        node_locations = []
        demands = []
        node_onoff = []

        # Create the routing index manager.
        manager = pywrapcp.RoutingIndexManager(
            # Users who haven't boarded yet are considered as two unique nodes each (pickup and delivery).
            # Passengers already onboard are considered as a single unique node (delivery only).
            len(self.reserved_users) * 2 + len(self.passengers) + 2 + 1,
            1,  # num mobilities
            0,  # depot
        )

        # Create Routing Model.
        routing = pywrapcp.RoutingModel(manager)

        depot = (
            self.moving.stop if self.moving else self.stop
        )  # either current stop or in-transit stop
        node_locations.append(depot)
        demands.append(
            len(self.passengers)
        )  # Treat the passengers as if they are picked up at the depot.
        node_onoff.append(None)

        # Define cost of each arc.
        def callback(from_index, to_index):
            # Convert from routing variable Index to location ID.
            from_loc = node_locations[manager.IndexToNode(from_index)]
            to_loc = node_locations[manager.IndexToNode(to_index)]
            duration = self.network.duration(from_loc.stop_id, to_loc.stop_id)
            return int(duration * 60)

        transit_callback_index = routing.RegisterTransitCallback(callback)
        routing.SetArcCostEvaluatorOfAllVehicles(transit_callback_index)

        window_start, window_end = self.window()
        if window_start is None and window_end is None:
            return None

        start_time = self.route_start_time(window_start)
        if start_time >= window_end:
            return None

        window_end_secs = self.env.elapsed_secs(window_end)
        if (
            self.env.elapsed_secs(new_user.desired_dept) > window_end_secs
            or self.env.elapsed_secs(new_user.desired_dept + new_user.ideal_duration)
            > window_end_secs
        ):
            return None

        # Add Distance constraint.
        dimension_name = "Time"
        routing.AddDimension(
            transit_callback_index,
            60 * 60 * 24,  # slack time (1 day)
            self.env.elapsed_secs(
                window_end
            ),  # must return to the depot within operating hours
            False,
            dimension_name,
        )
        time_dimension = routing.GetDimensionOrDie(dimension_name)

        time_dimension.CumulVar(routing.Start(0)).SetValue(
            self.env.elapsed_secs(start_time)
        )

        for user in self.passengers:
            dst_node = len(node_locations)
            dst_index = manager.NodeToIndex(dst_node)
            node_locations.append(user.dst)
            demands.append(-1)  # delivery
            node_onoff.append(OnOff(off=user))
            time_dimension.CumulVar(dst_index).SetRange(
                self.env.elapsed_secs(user.desired_dept + user.ideal_duration),
                self.env.elapsed_secs(
                    user.desired_dept + user.ideal_duration + self._max_delay_time
                ),
            )

        for user in (
            self._waiting_users | self._reserved_users | {new_user.user_id: new_user}
        ).values():
            org_node = len(node_locations)
            org_index = manager.NodeToIndex(org_node)
            node_locations.append(user.org)
            demands.append(1)  # pickup
            node_onoff.append(OnOff(on=user))

            dst_node = len(node_locations)
            dst_index = manager.NodeToIndex(dst_node)
            node_locations.append(user.dst)
            demands.append(-1)  # delivery
            node_onoff.append(OnOff(off=user))

            # Time window constraint
            time_dimension.CumulVar(org_index).SetRange(
                self.env.elapsed_secs(user.desired_dept),
                self.env.elapsed_secs(user.desired_dept + self._max_delay_time),
            )
            time_dimension.CumulVar(dst_index).SetRange(
                self.env.elapsed_secs(user.desired_dept + user.ideal_duration),
                self.env.elapsed_secs(
                    user.desired_dept + user.ideal_duration + self._max_delay_time
                ),
            )

            # Define Transportation Requests.
            routing.AddPickupAndDelivery(org_index, dst_index)
            routing.solver().Add(
                time_dimension.CumulVar(org_index) <= time_dimension.CumulVar(dst_index)
            )

        # Define pickup-delivery demands
        demand_callback_index = routing.RegisterUnaryTransitCallback(
            lambda index: demands[manager.IndexToNode(index)]
        )

        routing.AddDimensionWithVehicleCapacity(
            demand_callback_index,
            0,  # null capacity slack
            [self.capacity],  # vehicle maximum capacities
            True,  # start cumul to zero
            "Capacity",
        )

        assert len(node_locations) == manager.GetNumberOfNodes() == len(demands), (
            "Mismatch found, It might be a bug."
        )

        # Instantiate route start and end times to produce feasible times.
        routing.AddVariableMinimizedByFinalizer(
            time_dimension.CumulVar(routing.Start(0))
        )
        routing.AddVariableMinimizedByFinalizer(time_dimension.CumulVar(routing.End(0)))

        # Setting first solution heuristic.
        search_parameters = pywrapcp.DefaultRoutingSearchParameters()
        search_parameters.first_solution_strategy = (
            routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
        )

        # Add time limit
        search_parameters.time_limit.FromSeconds(10)

        # Solve the problem.
        solution = routing.SolveWithParameters(search_parameters)

        if not solution:
            return None

        route = []
        current = routing.Start(0)
        current = solution.Value(routing.NextVar(current))
        while not routing.IsEnd(current):
            node = manager.IndexToNode(current)
            location = node_locations[node]
            onoff = node_onoff[node]

            if onoff.on:
                route.append(StopTime(stop=location, on=[onoff.on]))
            if onoff.off:
                route.append(StopTime(stop=location, off=[onoff.off]))
            if routing.IsEnd(current):
                break
            current = solution.Value(routing.NextVar(current))

        return Route(route)

    def routes_appended_new_user(
        self, user: User, timeout_seconds: int = 30, max_stop_time_length: int = 20
    ):
        watchdog = TimeoutWatchDog(limit_seconds=float(timeout_seconds))
        routes = [
            Route(
                stop_times=[
                    StopTime(stop=passenger.dst, off=[passenger])
                    for passenger in passengers
                ]
            )
            for passengers in itertools.permutations(self.passengers)
        ]
        for user_ in (
            self._waiting_users | self._reserved_users | {user.user_id: user}
        ).values():
            new_routes = []
            for route in routes:
                if watchdog.limit_exceeded():
                    logger.warning(
                        f"abort calculation for appending a new user={user.user_id} to the car={self}: elapsed more than {watchdog.limit_seconds} seconds",
                    )
                    return []

                for i, k in itertools.combinations_with_replacement(
                    range(len(route.stop_times) + 1), 2
                ):
                    stop_times = [
                        StopTime(
                            stop=stop_time.stop, on=stop_time.on, off=stop_time.off
                        )
                        for stop_time in route.stop_times
                    ]
                    stop_times.insert(k, StopTime(stop=user_.dst, off=[user_]))
                    stop_times.insert(i, StopTime(stop=user_.org, on=[user_]))

                    r = Route(stop_times)
                    # exclude the duplicated pattern
                    if r in new_routes:
                        continue
                    # exclude the obviously inefficient pattern
                    if r.inefficient(self.passengers):
                        continue
                    # exclude the pattern that exceeds capacity
                    if len(self.passengers) + r.max_passengers > self.capacity:
                        continue
                    # exclude the pattern that exceeds max delay
                    if any(
                        value > self._max_delay_time
                        for value in Evaluation(self, r).values
                    ):
                        continue
                    if len(r.stop_times) > max_stop_time_length:
                        logger.debug(
                            f"skip a route for appending a new user={user.user_id} to the car={self}: exceeded max stop times length={max_stop_time_length}."
                        )
                        continue
                    new_routes.append(r)

            routes = list(new_routes)

        return routes

    def reserve(self, user: User, schedule: list[StopTime]):
        # Ensure that the user has not already reserved
        assert user.user_id not in self.users

        self._reserved_users.update({user.user_id: user})
        opening, _ = self.window()
        if (
            self.schedule.opens_at is None
            and opening is not None
            and self.env.datetime_now < opening
        ):
            self.schedule.opens_at = opening
            self.env.process(self._start_schedule_at_opening(opening))
        if self.schedule.opens_at is not None or (
            self.moving and self.schedule.current is None
        ):
            # Keep pickups queued until opening or until the depot return is done.
            self.schedule.stop_times = schedule
            return

        # Start the new schedule when the car is idle or waiting for a pickup.
        if not self.schedule.current or self.waiting_until_scheduled:
            if self.waiting_until_scheduled:
                self._wait_until_scheduled.interrupt()

            self._start_schedule(schedule[0].stop)

        self.schedule.update(schedule)

    def route_start_time(self, start_window: datetime):
        # A moving car becomes available at its next stop.
        # A new route can start when the car is available and service is open.
        available_at = self.moving.arrival if self.moving else self.env.datetime_now
        return max(start_window, available_at)

    def window(self) -> tuple[datetime | None, datetime | None]:
        now = self.env.datetime_now
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if trip := self.trip(today.date() - timedelta(days=1)):
            # Yesterday's service can start or end after midnight.
            start_window = today + trip.stop_time.start_window - timedelta(days=1)
            end_window = today + trip.stop_time.end_window - timedelta(days=1)
            if now < end_window:
                return start_window, end_window
        if trip := self.trip(today.date()):
            start_window = today + trip.stop_time.start_window
            end_window = today + trip.stop_time.end_window
            if now < end_window:
                return start_window, end_window
        if trip := self.trip(today.date() + timedelta(days=1)):
            # today's after midnight, maybe long time delay
            start_window = today + trip.stop_time.start_window + timedelta(days=1)
            end_window = today + trip.stop_time.end_window + timedelta(days=1)
            return start_window, end_window
        return None, None


class Route:
    def __init__(self, stop_times: list[StopTime]):
        def _normalize(a: list[StopTime], b: StopTime):
            return a[:-1] + [a[-1] + b] if a and a[-1].stop == b.stop else a + [b]

        self.stop_times = functools.reduce(_normalize, stop_times, [])

    def __eq__(self, other):
        if not isinstance(other, Route):
            return False
        return self.stop_times == other.stop_times

    @property
    def max_passengers(self):
        return max(
            itertools.accumulate(
                len(stop_time.on) - len(stop_time.off) for stop_time in self.stop_times
            )
        )

    def inefficient(self, passengers: typing.Collection[User]):
        passengers = set(passengers)
        for stop_time in self.stop_times:
            for user in passengers:
                # clearly inefficient for a passenger not to get off where he/she is scheduled to get off
                if user.dst == stop_time.stop and user not in stop_time.off:
                    return True
            passengers |= set(stop_time.on)
            passengers -= set(stop_time.off)
        return False


@dataclasses.dataclass
class StopTime:
    stop: Stop
    arrival: datetime = None
    departure: datetime = None
    on: list[User] = dataclasses.field(default_factory=list)
    off: list[User] = dataclasses.field(default_factory=list)

    def __eq__(self, other):
        if not isinstance(other, StopTime):
            return False
        return all(
            (
                self.stop == other.stop,
                set(self.on) == set(other.on),
                set(self.off) == set(other.off),
            )
        )

    def __add__(self, other: StopTime):
        assert self.stop is other.stop, (self.stop, other.stop)
        return StopTime(
            stop=self.stop,
            on=sorted(set(self.on + other.on), key=(self.on + other.on).index),
            off=sorted(set(self.off + other.off), key=(self.off + other.off).index),
        )


class Evaluation:
    def __init__(self, car: Car, plan: Route):
        self.car = car
        self.stop_times = plan.stop_times
        self.values = [timedelta(days=1)]
        self.value = timedelta(days=1)

        start_window, end_window = car.window()
        # unavailable
        if start_window is None:
            return

        previous = StopTime(
            stop=car.moving.stop if car.moving else car.stop,
            departure=car.route_start_time(start_window),
        )

        for previous_stop_time, stop_time in zip(
            [previous] + plan.stop_times, plan.stop_times
        ):
            stop_time.arrival = previous_stop_time.departure + timedelta(
                minutes=self.car.network.duration(
                    previous_stop_time.stop.stop_id, stop_time.stop.stop_id
                )
            )
            stop_time.departure = max(
                [
                    stop_time.arrival
                    + self.car.board_time * bool(stop_time.off)
                    + self.car.board_time * bool(stop_time.on)
                ]
                + [user.desired_dept + self.car.board_time for user in stop_time.on]
            )

        if plan.stop_times[-1].arrival <= end_window:
            self.values = [
                stop_time.arrival
                - user.desired_dept
                + self.car.board_time
                - user.ideal_duration
                for stop_time in plan.stop_times
                for user in stop_time.off
            ]
            self.value = sum(self.values, timedelta()) / len(self.values)

    def __lt__(self, other: Evaluation):
        return self.value < other.value


class CarSetting(typing.NamedTuple):
    mobility_id: str
    capacity: int
    trip: Trip
    stop: Stop


class CarManager:
    """responsible for processing across multiple on-demand buses."""

    def __init__(
        self,
        network: Network,
        event_queue: EventQueue,
        enable_ortools: bool,
        board_time: float,
        max_delay_time: float,
        settings: typing.Collection[CarSetting],
        max_calculation_seconds: int = 30,
        max_calculation_stop_times_length: int = 10,
    ):
        self.network = network
        self.event_queue = event_queue
        self.board_time: timedelta = timedelta(minutes=board_time)
        self.enable_ortools = enable_ortools
        self.max_delay_time: timedelta = timedelta(minutes=max_delay_time)
        self.max_calculation_seconds = max_calculation_seconds
        self.max_calculation_stop_times_length = max_calculation_stop_times_length
        self.mobilities: dict[str, Car] = {
            setting.mobility_id: Car(
                network=self.network,
                queue=self.event_queue,
                mobility_id=setting.mobility_id,
                capacity=setting.capacity,
                trip=setting.trip,
                stop=setting.stop,
                board_time=self.board_time,
                max_delay_time=self.max_delay_time,
            )
            for setting in settings
        }

    @property
    def env(self):
        return self.event_queue.env

    def depart(self, user_id: str):
        for mobility in self.mobilities.values():
            if user := mobility.find_reserved_user(user_id):
                mobility.user_ready(user)
                return user

    def reserve(self, user: User):
        self.env.process(self._reserve(user))

    def _reserve(self, user: User):
        yield self.env.timeout(0)

        if solution := self.minimum_delay(user):
            departure = None
            for stop_time in solution.stop_times:
                if user in stop_time.on:
                    departure = stop_time.departure - self.board_time
                if user in stop_time.off:
                    arrival = stop_time.arrival + self.board_time
                    assert departure
                    self.event_queue.reserved(
                        mobility=solution.car,
                        user=user,
                        departure=departure,
                        arrival=arrival,
                    )

            solution.car.reserve(user=user, schedule=solution.stop_times)

        else:
            self.event_queue.reserve_failed(user)

    def minimum_delay(self, user: User) -> Evaluation | None:
        if self.enable_ortools:
            return self.minimum_delay_by_ortools(user)
        else:
            return self.minimum_delay_by_brute_force(user)

    def _cars_for_reservation(self):
        for car in self.mobilities.values():
            start, _ = car.window()
            # Keep the previous service's passengers and stops out of the next day's plan.
            if start is not None and (
                self.env.datetime_now >= start
                or not (car.schedule.current or car.passengers)
            ):
                yield car

    def minimum_delay_by_ortools(self, user: User) -> Evaluation | None:
        return min(
            (
                Evaluation(mobility, route)
                for mobility in self._cars_for_reservation()
                if (route := mobility.solve_new_route(user))
            ),
            default=None,
        )

    def minimum_delay_by_brute_force(self, user: User) -> Evaluation | None:
        delays = [
            Evaluation(car, route)
            for car in self._cars_for_reservation()
            for route in car.routes_appended_new_user(
                user,
                timeout_seconds=self.max_calculation_seconds,
                max_stop_time_length=self.max_calculation_stop_times_length,
            )
        ]

        if len(delays):
            return min(delays)
