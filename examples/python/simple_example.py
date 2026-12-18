from ansys.visor.viewer import Visor
from ansys.visor.viewer.core.metadata import Metadata


def main():

    # input_file = "tests/files/many_blocks/many_blocks.vtm"
    input_file = "tests/files/piston_rod.vtkhdf"
    print('Instantiating Visor')
    # Initialize the Visor viewer
    visor = Visor(url='http://0.0.0.0:8081',
                  standalone=True,
                  rendering_mode="CLIENT")

    # Start the viewer with the specified file path
    print(f'Starting Visor viewer with input file: {input_file}')
    visor.start(
        input=input_file,
        timeout=0,
        metadata=Metadata(unit='m', name='Test VTM Scene'),
        blocking=True
    )

if __name__ == "__main__":
    main()



