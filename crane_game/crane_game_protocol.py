from opentrons.protocol_api import ProtocolContext
from opentrons.types import Mount, Point, Location
from typing import Any
import enum
import time
import struct
import usb.core
import usb.util
import pygame

# NOTE: If you want a nice front-end with game graphics to go with this, check out and
# push the app build at: https://github.com/Opentrons/opentrons/tree/holiday-frontend

metadata = {
    "protocolName": "Crane Game Protocol",
    "description": "Opentrons Crane Game to be played with an input system!",
    "author": "Opentrons R&D Team",
}

requirements = {
	"robotType": "Flex",
	"apiLevel": "2.31"
}

# Controller Input USB Global data
VENDOR_ID = 0x045E
PRODUCT_ID = 0x02DD

# Xbox One GIP initialization packet to wake up controller input streaming
XBOX_INIT_PACKET = bytes([0x05, 0x20, 0x00, 0x01, 0x00])

# Flag to control device input, used for XBox input control
USER_XBOX_INPUT = False
USER_JOYSTICK_INPUT = True
USE_TEST_INPUTS = False
DEADZONE = 0.2

class InputDirections(enum.Enum):
    TOWARDS_REAR = 1
    TOWARDS_FRONT = 2
    LEFT = 3
    RIGHT = 4
    REAR_LEFT = 5
    REAR_RIGHT = 6
    FRONT_LEFT = 7
    FRONT_RIGHT = 8
    DROP_CLAW = 9

# Minimum distance (mm) to move the gantry along the X and Y axes based on user input
# NOTE: Some napkin-math:  5mm @ 10 samples/sec means we'd cross all deck slots
# right to left (350mm~) in 7 seconds~ (not accounting for command exec time), if
# that feels too fast or slow we can adjust!
MIN_MOVE_DISTANCE = 2.5
MOVE_SCALE = 10.0 # Scales off the Joystick

# Maximum time (S) the user has to move the gantry around before the gripper tries to "Grab"
PLAY_TIMER = 30

# Set of test inputs for debugging the script - DISBALE FOR LIVE RUNS
TEST_INPUTS = [
    (InputDirections.TOWARDS_FRONT, 1),
    (InputDirections.TOWARDS_FRONT, 1),
    (InputDirections.TOWARDS_FRONT, 1),
    (InputDirections.TOWARDS_FRONT, 1),
    (InputDirections.TOWARDS_FRONT, 1),
    (InputDirections.LEFT, 1),
    (InputDirections.LEFT, 1),
    (InputDirections.LEFT, 1),
    (InputDirections.LEFT, 1),
    (InputDirections.LEFT, 1),
    (InputDirections.TOWARDS_REAR, 1),
    (InputDirections.RIGHT, 1),
]

def axis_to_queue_mapper(axes_data: list[float]) -> tuple[InputDirections, float] | None:
    """Collect directions of given Axes and submit them as user input."""
    used_directions: list[InputDirections] = []
    highest_val = 0.1
    # Joystick X is Axis 0
    # Joystick Y is Axis 1
    # Below we will use a deadzone buffer to account for stick drift
    for axis_idx, val in enumerate(axes_data):
        if axis_idx == 0 and val > DEADZONE:
            used_directions.append(InputDirections.RIGHT)
        elif axis_idx == 0 and val < DEADZONE * -1:
            used_directions.append(InputDirections.LEFT)
        if axis_idx == 1 and val > DEADZONE:
            used_directions.append(InputDirections.TOWARDS_FRONT)
        elif axis_idx == 1 and val < DEADZONE * -1:
            used_directions.append(InputDirections.TOWARDS_REAR)

        if abs(val) > highest_val:
            highest_val = abs(val)

    # Coordinate directions to input queue, accounting for diagonal inputs
    user_input_value = None
    if InputDirections.RIGHT in used_directions:
        if InputDirections.TOWARDS_FRONT in used_directions:
            user_input_value = (InputDirections.FRONT_RIGHT, highest_val * MOVE_SCALE)
        elif InputDirections.TOWARDS_REAR in used_directions:
            user_input_value = (InputDirections.REAR_RIGHT, highest_val * MOVE_SCALE)
        else:
            user_input_value = (InputDirections.RIGHT, highest_val * MOVE_SCALE)
    elif InputDirections.LEFT in used_directions:
        if InputDirections.TOWARDS_FRONT in used_directions:
            user_input_value = (InputDirections.FRONT_LEFT, highest_val * MOVE_SCALE)
        elif InputDirections.TOWARDS_REAR in used_directions:
            user_input_value = (InputDirections.REAR_LEFT, highest_val * MOVE_SCALE)
        else:
            user_input_value = (InputDirections.LEFT, highest_val * MOVE_SCALE)
    elif InputDirections.TOWARDS_REAR in used_directions:
        user_input_value = (InputDirections.TOWARDS_REAR, highest_val * MOVE_SCALE)
    elif InputDirections.TOWARDS_FRONT in used_directions:
        user_input_value = (InputDirections.TOWARDS_FRONT, highest_val * MOVE_SCALE)

    return user_input_value


def xbox_usb_reader(ep_in: Any) -> tuple[InputDirections, float]:
    """Background thread that reads raw USB packets and posts axis events."""
    input_values = None
    try:
        data = ep_in.read(ep_in.wMaxPacketSize, timeout=100)

        # Packet ID 0x20 is the standard Xbox input report (18 bytes)
        if len(data) >= 18 and data[0] == 0x20:
            # Unpack signed 16-bit integers (little-endian) from bytes 10..17
            lx, ly, rx, ry = struct.unpack("<hhhh", bytes(data[10:18]))

            # Normalize to generic Joystick's -1.0 to 1.0 range (invert Y so up is -1.0, matching SDL)
            axes = [
                max(-1.0, lx / 32767.0),
                max(-1.0, -ly / 32767.0),
                max(-1.0, rx / 32767.0),
                max(-1.0, -ry / 32767.0),
            ]

            input_values = axis_to_queue_mapper(axes)

    except usb.core.USBTimeoutError:
        pass
    except usb.core.USBError as e:
        print(f"USB disconnected or error: {e}")
        pass

    return input_values



def run(ctx: ProtocolContext):
    # NOTE: The logic for this protocol is as follows:
    # 1. Assert that the player wants to start by "Unpausing"
    # 2. During play, move the gripper through inputs until play time expires
    # NOTE: input sample is collected from desired input device once per tick
    # 3. During play, a user can click a "Drop Claw" button to end the game early
    # 4. When time is up, the gripper will:
    #    (1). Move down to near-deck level and execute `close_gripper_jaw`
    #    (2). Retract fully
    #    (3). Return to the Waste Chute (Prize Chute) and execute `open_gripper_jaw`
    # 5. At the end of the "Game" the protocol will cleanly teardown related device connections

    pygame.init()
    pygame.joystick.init()
    dev = None # Optional Xbox Controller Interface
    ep_in = None
    if USER_XBOX_INPUT:
        # Initialize the XBOX Controller
            dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
            if dev is None:
                print("Xbox controller not found on USB.")
                return

            # Claim interface 0 (main gamepad interface)
            if dev.is_kernel_driver_active(0):
                dev.detach_kernel_driver(0)
            dev.set_configuration()
            usb.util.claim_interface(dev, 0)

            cfg = dev.get_active_configuration()
            intf = cfg[(0, 0)]
            ep_in = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN,
            )
            ep_out = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT,
            )

            # Send initialization packet so the controller starts sending stick/button data
            ep_out.write(XBOX_INIT_PACKET)

    joy = None
    if USER_JOYSTICK_INPUT:
        joy = pygame.joystick.Joystick(0)
        joy.init()

    def _get_input() -> tuple[InputDirections, float] | None:
        """Get the input based on global input source settings"""
        if USER_XBOX_INPUT:
            return xbox_usb_reader(ep_in)
        elif USER_JOYSTICK_INPUT:
            pygame.event.pump()
            def _sample_joy():
                user_input_value = None
                if joy is not None:
                    # Usually axis run in pairs, up/down for one, and left/right for the other.
            
                    axes_data: list[float] = []
                    axes_data.append(joy.get_axis(0)) # X Axis
                    axes_data.append(joy.get_axis(1)) # Y Axis
            
                    user_input_value = axis_to_queue_mapper(axes_data)
            
                    # Quick drop the claw and end the game early if the "Drop" buttons are pressed
                    # NOTE: On the Joystick USB Controller, these are the two Blue buttons above the stick.
                    if joy.get_button(0) == 1 or joy.get_button(1) == 1:
                        user_input_value = (InputDirections.DROP_CLAW, 0)
                return user_input_value
            return _sample_joy()

        elif USE_TEST_INPUTS:
            if len(TEST_INPUTS) > 0:
                return TEST_INPUTS.pop(0)
        return None

    prize_chute = ctx.load_waste_chute()

    # We load a fake plate to get a low but safe "grip height" off the deck
    fake_plate = ctx.load_labware(load_name="opentrons_96_wellplate_200ul_pcr_full_skirt", location="A1")

    def _grab_prize():
        """Move the gripper towards the deck at it's current location, and then closes the jaws."""

        ctx.comment("grabbing") # NOTE: This is needed by the front end, don't delete!
        # If we stall while picking up a prize, just keep going and close the jaws
        try:
            ctx.robot.move_axes_to(
                axis_map= {"Z_G": fake_plate.highest_z},
            )
        except Exception:
            pass
        try:
            ctx.robot.close_gripper_jaw()
        except Exception:
            pass

    def _dump_prize():
        """Moves the gripper to the `Prize Chute` and lets go of whatever it has (or has not!)."""
        # NOTE: Weirdly enough, the WasteChute location isn't considered a valid `Location` type
        # todo(chb, 2026-11-13): Make a legit JIRA ticket about that one - thats a real bug

        # Because we can stall while moving prizes, just attempt several times before giving up.
        for i in range(5):
            try:
                ctx.robot.move_to(
                    mount=Mount.EXTENSION, 
                    destination=Location(
                        point=Point(x=392.0, y=13.0, z=prize_chute.height + 5.0),
                        labware=None,
                    )
                )
                break
            except Exception:
                try:
                    ctx.home()
                except Exception:
                    pass
                pass

        for i in range(5):
            try:
                ctx.robot.open_gripper_jaw()
                try:
                    # Slide to the right to knock any prize out of the paddles
                    ctx.robot.move_to(
                        mount=Mount.EXTENSION, 
                        destination=Location(
                            point=Point(x=542, y=13.0, z=prize_chute.height + 5.0),
                            labware=None,
                        )
                    )
                except Exception:
                    pass
                break
            except Exception:
                try:
                    ctx.home()
                except Exception:
                    pass
                pass

    # Gameplay Logic
    hw_api = ctx._core.get_hardware()
    ctx.home()
    ctx.pause(msg="Begin Playing Crane Game")
    start_time = time.monotonic()
    while time.monotonic() - start_time <= PLAY_TIMER:
        # Process user inputs to move the gantry around
        input_result = _get_input()
        if input_result is not None:
            direction = input_result[0]
            multiplier = input_result[1]
            match direction:
                case InputDirections.TOWARDS_REAR:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=0, y=MIN_MOVE_DISTANCE * multiplier, z=0))

                case InputDirections.TOWARDS_FRONT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=0, y=(MIN_MOVE_DISTANCE * -1) * multiplier, z=0))

                case InputDirections.RIGHT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=MIN_MOVE_DISTANCE * multiplier, y=0, z=0))
                    
                case InputDirections.LEFT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=(MIN_MOVE_DISTANCE * -1) * multiplier, y=0, z=0))
                    
                case InputDirections.REAR_LEFT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=(MIN_MOVE_DISTANCE * -1) * multiplier, y=MIN_MOVE_DISTANCE * multiplier, z=0))
                    
                case InputDirections.REAR_RIGHT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=MIN_MOVE_DISTANCE * multiplier, y=MIN_MOVE_DISTANCE * multiplier, z=0))
                    
                case InputDirections.FRONT_LEFT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=(MIN_MOVE_DISTANCE * -1) * multiplier, y=(MIN_MOVE_DISTANCE * -1) * multiplier, z=0))
                    
                case InputDirections.FRONT_RIGHT:
                    hw_api.move_rel(mount=Mount.EXTENSION, delta=Point(x=MIN_MOVE_DISTANCE * multiplier, y=(MIN_MOVE_DISTANCE * -1) * multiplier, z=0))

                case InputDirections.DROP_CLAW:
                    # QUIT THE GAME EARLY, DROP THE CLAW!
                    break

    # Game timer has expired - attempt to grab and return a prize
    _grab_prize()
    _dump_prize()

    ctx.comment("GAME OVER!!!! Hope you got something!")

    if USER_XBOX_INPUT and dev is not None:
        usb.util.release_interface(dev, 0)

    pygame.quit()