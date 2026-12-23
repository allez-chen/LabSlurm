// Short boot-only CUDA load and deterministic memory check. Never resets the GPU.
#include <cuda_runtime.h>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <vector>

#define CHECK(call) do { cudaError_t err = (call); if (err != cudaSuccess) { \
    std::fprintf(stderr, "%s: %s\n", #call, cudaGetErrorString(err)); return 2; } } while (0)

constexpr unsigned N = 1u << 23;
__global__ void exercise(unsigned *buffer, unsigned seed) {
    unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    unsigned v = buffer[i] ^ seed;
    #pragma unroll 4
    for (int j=0; j<128; ++j) v = v * 1664525u + 1013904223u;
    buffer[i] = v;
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    int count = 0;
    CHECK(cudaGetDeviceCount(&count));
    if (count < 1 || count != std::atoi(argv[1])) return 3;
    std::vector<unsigned> host(N);
    for (int device=0; device<count; ++device) {
        CHECK(cudaSetDevice(device));
        char pci[32];
        CHECK(cudaDeviceGetPCIBusId(pci,sizeof(pci),device));
        unsigned *buffer = nullptr;
        CHECK(cudaMalloc(&buffer, N*sizeof(unsigned)));
        using Clock = std::chrono::steady_clock;
        auto begin = Clock::now();
        unsigned rounds = 0;
        // Two host-generated passes with full readback around a timed load.
        for (int pass=0; pass<2; ++pass) {
            unsigned seed = 0x9e3779b9u + pass;
            for (unsigned i=0; i<N; ++i) host[i] = i ^ seed;
            CHECK(cudaMemcpy(buffer,host.data(),N*sizeof(unsigned),cudaMemcpyHostToDevice));
            exercise<<<N/256,256>>>(buffer,seed);
            CHECK(cudaGetLastError());
            CHECK(cudaMemcpy(host.data(),buffer,N*sizeof(unsigned),cudaMemcpyDeviceToHost));
            unsigned mul=1, add=0;
            for (int j=0; j<128; ++j) { mul*=1664525u; add=add*1664525u+1013904223u; }
            for (unsigned i=0;i<N;++i) if (host[i]!=i*mul+add) {
                std::fprintf(stderr,"CUDA mismatch %s offset %u\n",pci,i);
                return 4;
            }
            if (!pass) {
                begin = Clock::now();
                do {
                    for (int j=0;j<16;++j) exercise<<<N/256,256>>>(buffer,rounds++);
                    CHECK(cudaGetLastError());
                    CHECK(cudaDeviceSynchronize());
                } while (Clock::now()-begin < std::chrono::seconds(3));
            }
        }
        CHECK(cudaFree(buffer));
        std::printf("PASS %s rounds=%u\n",pci,rounds);
    }
    return 0;
}
